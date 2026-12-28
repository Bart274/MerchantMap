"""Send the data received on /game_webhook on to other maps and tools."""

import logging
import queue
import threading
import uuid

import requests

from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SECRET_HEADER = "X-Merchant-Passthrough-Secret"
# The ids of the maps that sent the data on, so maps that forward to each other do not keep sending it around.
FORWARDED_HEADER = "X-Merchant-Forwarded-By"

QUEUE_SIZE = 500
TIMEOUT = 10


def parse_target(target):
    """Return the url and the secret of a game-webhook-forward setting, <url> or <url>|<secret>, or None when it is
    not an http(s) url."""
    url, _, secret = target.strip().partition("|")
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return url, secret.strip()


class Forwarder:
    """Posts to every target from a thread and a queue of its own: a slow or absent one delays neither the app nor
    the other targets. Data that cannot be delivered is dropped, as the app sends new data at every scan."""

    def __init__(self, targets):
        self.instance_id = uuid.uuid4().hex
        self.targets = []
        for number, target in enumerate(targets, start=1):
            if not target.strip():
                continue
            parsed = parse_target(target)
            if parsed:
                self.targets.append((*parsed, queue.Queue(maxsize=QUEUE_SIZE)))
            else:
                log.error("Url %d of game-webhook-forward is not an http(s) url, it is ignored.", number)

    def start(self):
        for url, secret, target_queue in self.targets:
            log.info("Forwarding the data of /game_webhook to %s.", self._name(url))
            threading.Thread(
                target=self._worker, name="forwarder", args=(url, secret, target_queue), daemon=True
            ).start()

    def forward(self, body, forwarded_by=""):
        """Queue body, the JSON bytes received, for every target. forwarded_by is the FORWARDED_HEADER received."""
        if not self.targets:
            return
        instance_ids = [instance_id.strip() for instance_id in forwarded_by.split(",") if instance_id.strip()]
        if self.instance_id in instance_ids:
            return
        header = ",".join([*instance_ids, self.instance_id])
        for url, _, target_queue in self.targets:
            try:
                target_queue.put_nowait((body, header))
            except queue.Full:
                log.warning("Too much data is waiting for %s, the new data is not forwarded.", self._name(url))

    @staticmethod
    def _name(url):
        """Return the url for the logs, without a user, password or query that can hold a secret."""
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"

    def _worker(self, url, secret, target_queue):
        while True:
            body, header = target_queue.get()
            headers = {"Content-Type": "application/json", FORWARDED_HEADER: header}
            if secret:
                headers[SECRET_HEADER] = secret
            try:
                # A redirect would turn the POST into a GET without the data: it is logged as a failure instead.
                response = requests.post(url, data=body, headers=headers, timeout=TIMEOUT, allow_redirects=False)
                if response.status_code >= 300:
                    log.warning("Forwarding to %s failed: HTTP %d.", self._name(url), response.status_code)
            except Exception as e:
                # Only the type: the message can hold the whole url.
                log.warning("Forwarding to %s failed: %s.", self._name(url), type(e).__name__)
