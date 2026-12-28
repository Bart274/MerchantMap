import calendar
import hmac
import logging
import json
import time

import requests

from datetime import UTC, datetime
from bisect import bisect_left
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    render_template,
    request,
    send_from_directory,
    json,
)
from flask.json.provider import DefaultJSONProvider
from flask_compress import Compress
from urllib.parse import urlparse

from .models import (
    ScannedLocation,
    Account,
    Location,
    LocationAction,
    Settlement,
    CommodityType,
    Commodity,
    LandTypeCommodity,
    RankingArea,
    RankingEntry,
    RANKING_AREA_TYPES,
    Versions,
)
from .utils import get_args, now, dottedQuadToNum
from .blacklist import fingerprints
from .forwarder import FORWARDED_HEADER, Forwarder


log = logging.getLogger(__name__)
compress = Compress()


def parse_data_from_url(url):
    lat = 0
    lng = 0
    uuid = ""
    scope_id = ""
    light = 0

    parsed_url = urlparse(url)
    requested_endpoint = parsed_url.path.replace("/v1/", "").replace("/", "")
    query = parsed_url.query.split("&")
    for param in query:
        if "lat=" in param:
            lat = float(param.replace("lat=", ""))
        elif "lng=" in param:
            lng = float(param.replace("lng=", ""))
        elif "uuid=" in param:
            uuid = param.replace("uuid=", "")
        elif "scope_id=" in param:
            scope_id = param.replace("scope_id=", "")
        elif "light=" in param:
            light = int(param.replace("light=", ""))

    lat = round(lat, 5)
    lng = round(lng, 5)

    return requested_endpoint, lat, lng, uuid, scope_id, light


def get_requested_data_dict(requested_data):
    result = {}

    try:
        query = requested_data.split("&")
        for param in query:
            param_split = param.split("=")
            if len(param_split) > 1:
                result[param_split[0]] = param_split[1]
    except Exception as e:
        log.info(str(e))

    return result


def _image_base_url():
    args = get_args()

    return f"https://{args.image_base_domain}.com/static/"


def _int_or_none(value):
    """Return value as an int, or None when it is missing or not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value):
    """Return value as a float, or None when it is missing or not a number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class MerchantApp(Flask):

    def __init__(self, import_name, **kwargs):
        self.db_update_queue = kwargs.get("db_update_queue")
        kwargs.pop("db_update_queue")
        super(MerchantApp, self).__init__(import_name, **kwargs)
        compress.init_app(self)

        self.control_flags = None
        self.heartbeat = None
        self.current_location = None

        args = get_args()

        self.blacklist = []
        self.blacklist_keys = []

        # Started by runserver.py.
        self.forwarder = Forwarder(args.game_webhook_forward)

        # Routes
        self.json = CustomJSONProvider(self)
        self.route("/", methods=["GET"])(self.fullmap)
        self.route("/raw_data", methods=["GET"])(self.raw_data)
        self.route("/account_data", methods=["GET"])(self.get_accountdata)
        self.route("/location_data", methods=["GET"])(self.get_locationdata)
        self.route("/commodities", methods=["GET"])(self.get_commodities)

        self.route("/settlements", methods=["GET"])(self.settlementview)
        self.route("/raw_settlements", methods=["POST"])(self.raw_settlements)
        self.route("/claimable", methods=["GET"])(self.claimableview)
        self.route("/raw_claimable", methods=["POST"])(self.raw_claimable)

        self.route("/herds", methods=["GET"])(self.herdview)
        self.route("/raw_herds", methods=["POST"])(self.raw_herds)

        self.route("/ruines", methods=["GET"])(self.ruineview)
        self.route("/raw_ruines", methods=["POST"])(self.raw_ruines)

        self.route("/rankings", methods=["GET"])(self.rankingsview)
        self.route("/raw_rankings", methods=["POST"])(self.raw_rankings)
        self.route("/leaderboard", methods=["GET"])(self.leaderboardview)
        self.route("/raw_leaderboard", methods=["POST"])(self.raw_leaderboard)
        if not args.map_only:
            self.route("/rankings_refresh", methods=["POST"])(self.rankings_refresh)
            self.route("/rankings_track", methods=["POST"])(self.rankings_track)
            self.route("/settlement_base_commodity", methods=["POST"])(self.settlement_base_commodity)
        # When the areas were last fetched from the public API: the button cannot fetch them again within a minute.
        self.ranking_areas_fetched = None

        if not args.map_only:
            self.route("/game_webhook", methods=["GET", "POST"])(self.game_webhook)
            self.route("/admin", methods=["GET"])(self.adminview)
            self.route("/raw_admin", methods=["POST"])(self.raw_admin)
            self.route("/admin_delete", methods=["POST"])(self.admin_delete)

        self.route("/search_control", methods=["GET"])(self.get_search_control)
        self.route("/search_control", methods=["POST"])(self.post_search_control)
        self.route("/robots.txt", methods=["GET"])(self.render_robots_txt)
        self.route("/serviceWorker.min.js", methods=["GET"])(self.render_service_worker_js)

        self.accounts = {}

    def render_robots_txt(self):
        return render_template("robots.txt")

    def render_service_worker_js(self):
        return send_from_directory("static/dist/js", "serviceWorker.min.js")

    def _get_account(self, ip=None, uuid=None):
        # log.info("Trying to get account with ip: '%s' and uuid: '%s'" % (ip, uuid))
        account = None
        if uuid:
            account = Account.get_by_id(uuid)
            if account:
                self.accounts[account["ip"]] = account
        elif ip:
            account = Account.get_by_ip(ip)
            if account:
                self.accounts[ip] = account

        # log.info("Found account: %s" % account["username"])

        return account

    def game_webhook(self):
        if request.method == "GET":
            request_json = request.args
        else:
            request_json = request.get_json()

        log.info("Request_json from ip %s: %s" % (request.remote_addr, json.dumps(request_json)))

        ip = request.remote_addr
        data = request_json

        if data:
            if request.method == "POST":
                self.forwarder.forward(request.get_data(), request.headers.get(FORWARDED_HEADER, ""))
            return self.parse_map_game_data(data, ip)

        return "wrong"

    def parse_map_game_data(self, data, ip):
        now_date = datetime.now(UTC).replace(tzinfo=None)

        accounts = {}
        locations = {}
        location_actions = {}
        settlements = {}

        center = data.get("center", {})
        player = data.get("player", {})
        locations_dict = data.get("locations", [])
        # The app sends None when it has no realm.
        realms_dict = data.get("realm") or []
        if not center or not player or not locations_dict:
            return "error"

        scout_size = data.get("scout_size")

        lat = center.get("lat", 0)
        lng = center.get("lng", 0)

        player_id = player.get("id", 0)
        call_title = player.get("call_title", "")
        player_username = call_title

        player = Account.get_by_id(player_id)
        if player["username"]:
            player_username = player["username"]

        account_data = {
            "uuid": player_id,
            "username": player_username,
            "latitude": round(lat, 5),
            "longitude": round(lng, 5),
            "call_title": call_title,
            "last_scanned": now_date,
            "last_ip": ip,
        }
        accounts[player_id] = account_data

        for location_dict in locations_dict:
            uuid = location_dict.get("id", "")
            coordinates = location_dict.get("coordinates", {})
            latitude = coordinates.get("lat", 0)
            longitude = coordinates.get("lng", 0)
            occupation_id = location_dict.get("occupation_id") or 0
            location_player_id = location_dict.get("player_id", None)
            player_name = location_dict.get("player_name", None)
            name = location_dict.get("name", None)
            has_treasure = location_dict.get("has_treasure", False)
            newly_created = location_dict.get("newly_created", False)

            location_data = {
                "uuid": uuid,
                "latitude": round(latitude, 5),
                "longitude": round(longitude, 5),
                "player_id": location_player_id,
                "player_name": player_name,
                "name": name,
                "has_treasure": has_treasure,
                "newly_created": newly_created,
                "last_scanned": now_date,
            }

            # The app sends None for a number it does not have: the one stored is kept.
            for key in ("land_type_id", "district_id", "occupation_id"):
                if location_dict.get(key) is not None:
                    location_data[key] = location_dict[key]
            if "population" in location_dict:
                location_data["population"] = location_dict["population"]
            if "player_relation" in location_dict:
                location_data["player_relation"] = location_dict["player_relation"]
            if 20 <= occupation_id <= 23:
                location_data["gentle_possible"] = True
            if 30 <= occupation_id <= 37:
                location_data["excavate_possible"] = True

            if (20 <= occupation_id <= 23) or (30 <= occupation_id <= 37):
                location_action_uuid = f"{uuid}_{player_id}"
                location_action_data = {
                    "uuid": location_action_uuid,
                    "location_id": uuid,
                    "player_id": player_id,
                    "gentle_done": location_dict.get("gentle_done", False),
                    "excavate_done": location_dict.get("excavate_done", False),
                }
                location_actions[location_action_uuid] = location_action_data

            locations[uuid] = location_data

        settlement_uuids = []
        for realm_dict in realms_dict:
            uuid = realm_dict.get("id", 0)
            location_id = realm_dict.get("location_id", 0)
            name = realm_dict.get("name", "")
            settlement_type = realm_dict.get("type", "")
            settlement_type_id = realm_dict.get("type_id") or 0
            coordinates = realm_dict.get("coordinates", {})
            latitude = coordinates.get("lat", 0)
            longitude = coordinates.get("lng", 0)
            population = realm_dict.get("population", 0)
            max_population = realm_dict.get("max_population", 0)
            cultural_score = realm_dict.get("cultural_score", 0)
            daily_gold = realm_dict.get("daily_gold", 0)
            stock_count = realm_dict.get("stock_count", 0)
            max_storage = realm_dict.get("max_storage", 0)
            corruption_days = realm_dict.get("corruption_days", 0)
            corruption_cost = realm_dict.get("corruption_cost", 0)

            location_data = {
                "uuid": location_id,
                "latitude": round(latitude, 5),
                "longitude": round(longitude, 5),
                "player_id": player_id,
                "name": name,
                "last_scanned": now_date,
            }
            visited = True
            if location_id not in locations:
                locations[location_id] = location_data
                visited = False

            # Only the columns of the game data: base_commodity_id is chosen by the user and the upsert keeps it.
            settlement_data = {
                "uuid": uuid,
                "location_id": location_id,
                "player_id": player_id,
                "name": name,
                "settlement_type": settlement_type,
                "settlement_type_id": settlement_type_id,
                "population": population,
                "max_population": max_population,
                "cultural_score": cultural_score,
                "daily_gold": daily_gold,
                "stock_count": stock_count,
                "max_storage": max_storage,
                "corruption_days": corruption_days,
                "corruption_cost": corruption_cost,
                "last_scanned": now_date,
            }
            if visited:
                settlement_data["last_visited"] = now_date
            settlements[uuid] = settlement_data
            settlement_uuids.append(uuid)

        if settlement_uuids:
            with Settlement.database():
                Settlement.delete().where(
                    (~(Settlement.uuid << settlement_uuids)) & (Settlement.player_id == player_id)
                ).execute()

        if lat != 0 and lng != 0:
            scan_location = ScannedLocation.get_by_loc([lat, lng])
            if scout_size:
                scan_location["scout_size"] = scout_size
            ScannedLocation.update_band(scan_location, now_date)
            self.db_update_queue.put((ScannedLocation, {0: scan_location}))

        if accounts:
            self.db_update_queue.put((Account, accounts))

        if locations:
            self.db_update_queue.put((Location, locations))

        if location_actions:
            self.db_update_queue.put((LocationAction, location_actions))

        if settlements:
            self.db_update_queue.put((Settlement, settlements))

        return "ok"

    def fetch_static_data(self):
        """Fetch the static data from the game API, as the app does, and store it. Return whether it worked."""
        args = get_args()
        headers = {
            "Accept": "application/json",
            # The API answers 426 update_required unless the request identifies a supported app version.
            "X-App-Version": args.static_data_app_version,
            "X-App-Platform": args.static_data_app_platform,
            "Accept-Language": args.static_data_app_language,
        }
        try:
            response = requests.get(args.static_data_url, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json().get("data", {})
        except (requests.RequestException, ValueError) as e:
            log.warning("Fetching the static data from %s failed: %s", args.static_data_url, e)
            return False

        if not data:
            log.warning("The static data from %s is empty.", args.static_data_url)
            return False

        self.parse_static_data(data)
        log.info("Static data version %s fetched.", data.get("version", ""))
        return True

    def public_api_get(self, path):
        """GET path of the public API of the game, as merchantbot does. Return the response, or None without one."""
        url = f"{get_args().public_api_url.rstrip('/')}/{path}"
        try:
            return requests.get(url, headers={"Accept": "application/json"}, timeout=10)
        except requests.RequestException as e:
            log.warning("Fetching %s failed: %s", url, e)
            return None

    def fetch_ranking_areas(self):
        """Fetch the continents, countries and regions of the public API and store them, with the world.

        Return the number of areas of each type and the number of new ones, or None when the API did not answer.
        """
        now_date = datetime.now(UTC).replace(tzinfo=None)
        rows = [RankingArea.world_row(now_date)]
        for area_type, path in (("continent", "continents"), ("country", "countries"), ("region", "regions")):
            response = self.public_api_get(path)
            if response is None or not response.ok:
                log.warning("Fetching the %s of the public API failed.", path)
                return None
            try:
                items = (response.json().get("data") or {}).get(path) or []
            except ValueError:
                log.warning("The %s of the public API are not JSON.", path)
                return None
            for item in items:
                if item.get("id") is None:
                    continue
                rows.append(
                    {
                        "uuid": RankingArea.make_uuid(area_type, item["id"]),
                        "area_type": area_type,
                        "area_id": item["id"],
                        "name": item.get("name") or "",
                        "code": item.get("code") or item.get("country_code"),
                        "continent_id": item.get("continent_id"),
                        "country_id": item.get("country_id"),
                        "last_scanned": now_date,
                    }
                )
        new = RankingArea.store_areas(rows)
        counts = {area_type: sum(1 for row in rows if row["area_type"] == area_type) for area_type in RANKING_AREA_TYPES}
        log.info("Fetched the areas of the public API: %s, %d new.", counts, new)
        return {"counts": counts, "new": new}

    def fetch_next_ranking(self):
        """Fetch the ranking of the next tracked area that needs it (RankingArea.next_to_fetch), as merchantbot does.

        ranking_updated is set when the API answered, also with a 4xx that will not fix itself; without an answer or
        on a server error the area is tried again on the next run. Return None when no area needs fetching, else
        whether the ranking was fetched.
        """
        now_date = datetime.now(UTC).replace(tzinfo=None)
        area = RankingArea.next_to_fetch(now_date)
        if area is None:
            return None
        if area["area_type"] == "world":
            path = "rankings/world?limit=100"
        else:
            path = f"rankings/{area['area_type']}/{area['area_id']}?limit=100"

        response = self.public_api_get(path)
        if response is None or response.status_code >= 500:
            log.warning("Fetching the ranking of %s failed, tried again on the next run.", area["name"])
            return False
        if response.ok:
            try:
                data = response.json().get("data") or {}
            except ValueError:
                log.warning("The ranking of %s is not JSON, tried again on the next run.", area["name"])
                return False
            entries = data.get("entries", data.get("rankings", []))
            if entries:
                count = RankingEntry.replace_ranking(area["uuid"], entries, now_date)
                log.info("Fetched the ranking of %s: %d positions.", area["name"], count)
        else:
            log.warning("The ranking of %s returned HTTP %s.", area["name"], response.status_code)
        RankingArea.set_ranking_updated(area["uuid"], now_date)
        return response.ok

    def fetch_rankings_loop(self, interval_seconds):
        """Fetch the ranking of one tracked area every interval_seconds, so each is fetched once a day."""
        while True:
            try:
                self.fetch_next_ranking()
            except Exception as e:
                log.exception("Fetching the rankings failed: %s.", e)
            time.sleep(interval_seconds)

    def fetch_static_data_loop(self, interval_minutes):
        while True:
            try:
                self.fetch_static_data()
            except Exception as e:
                log.exception("Processing the static data failed: %s.", e)
            time.sleep(interval_minutes * 60)

    def parse_static_data(self, data):
        """Store the commodity types, commodities and land type commodities of the static data."""
        commodity_types = {}
        commodities = {}
        land_type_commodities = {}

        for static_commodity_type in data.get("commodity_types", []):
            commodity_type_id = static_commodity_type.get("id", 0)
            if not commodity_type_id:
                continue
            commodity_types[commodity_type_id] = {
                "uuid": commodity_type_id,
                "name": static_commodity_type.get("name", ""),
                "parent_id": static_commodity_type.get("parent_id", 0),
                "level": static_commodity_type.get("level", 0),
                "image": static_commodity_type.get("image", ""),
                "buying_price": static_commodity_type.get("buying_price", 0),
                "premium_price": static_commodity_type.get("premium_price", 0),
            }

        for static_commodity in data.get("commodities", []):
            commodity_id = static_commodity.get("id", 0)
            if not commodity_id:
                continue
            commodities[commodity_id] = {
                "uuid": commodity_id,
                "name": static_commodity.get("name", ""),
                "image": static_commodity.get("image", ""),
                "commodity_type_id": static_commodity.get("type_id", 0),
                "tribal": static_commodity.get("tribal", False),
                "selling_price": static_commodity.get("selling_price", 0),
                "buying_price": static_commodity.get("buying_price", 0),
                "description": (static_commodity.get("description") or "")[:250],
            }

        land_type_ids = set()
        for static_land_type_commodity in data.get("land_type_commodities", []):
            land_type_id = static_land_type_commodity.get("land_type_id", 0)
            commodity_id = static_land_type_commodity.get("commodity_id", 0)
            if not land_type_id or not commodity_id:
                continue
            land_type_ids.add(land_type_id)
            uuid = LandTypeCommodity.make_uuid(land_type_id, commodity_id)
            land_type_commodities[uuid] = {
                "uuid": uuid,
                "land_type_id": land_type_id,
                "commodity_id": commodity_id,
                "yield_percentage": static_land_type_commodity.get("yield_percentage", 0),
            }

        if commodity_types:
            self.db_update_queue.put((CommodityType, commodity_types))
        if commodities:
            self.db_update_queue.put((Commodity, commodities))
        if land_type_commodities:
            # A land type commodity left out of a new version is removed: drop those of the land types in the data.
            stale = LandTypeCommodity.delete().where(
                LandTypeCommodity.land_type_id.in_(list(land_type_ids))
                & LandTypeCommodity.uuid.not_in(list(land_type_commodities))
            )
            with LandTypeCommodity.database():
                stale.execute()
            self.db_update_queue.put((LandTypeCommodity, land_type_commodities))

        try:
            static_version = int(data.get("version", 0))
        except (TypeError, ValueError):
            static_version = 0
        if static_version:
            with Versions.database():
                if not Versions.update(val=static_version).where(Versions.key == "static_version").execute():
                    Versions.insert({Versions.key: "static_version", Versions.val: static_version}).execute()

    def validate_request(self):
        args = get_args()

        # Get real IP behind trusted reverse proxy.
        ip_addr = request.remote_addr
        if ip_addr in args.trusted_proxies:
            ip_addr = request.headers.get("X-Forwarded-For", ip_addr)

        if request.path == "/game_webhook" and args.map_security:
            entered_secret = request.headers.get("X-Merchant-Passthrough-Secret", "")
            if not entered_secret:
                log.debug("Denied access because secret is missing.")
                abort(403)
            if entered_secret not in args.map_security:
                abort(403)

        # Make sure IP isn't blacklisted.
        if self._ip_is_blacklisted(ip_addr):
            log.debug("Denied access to %s: blacklisted IP.", ip_addr)
            abort(403)

        return

    def _ip_is_blacklisted(self, ip):
        if not self.blacklist:
            return False

        # Get the nearest IP range
        pos = max(bisect_left(self.blacklist_keys, int(dottedQuadToNum(ip))) - 1, 0)
        ip_range = self.blacklist[pos]

        start = dottedQuadToNum(ip_range[0])
        end = dottedQuadToNum(ip_range[1])

        return start <= dottedQuadToNum(ip) <= end

    def set_control_flags(self, control):
        self.control_flags = control

    def set_heartbeat_control(self, heartb):
        self.heartbeat = heartb

    def set_current_location(self, location):
        self.current_location = location

    def get_search_control(self):
        return jsonify({"status": not self.control_flags["search_control"].is_set()})

    def post_search_control(self):
        args = get_args()
        if not args.search_control or args.on_demand_timeout > 0:
            return "Search control is disabled", 403
        action = request.args.get("action", "none")
        if action == "on":
            self.control_flags["search_control"].clear()
            log.info("Search thread resumed")
        elif action == "off":
            self.control_flags["search_control"].set()
            log.info("Search thread paused")
        else:
            return jsonify({"message": "invalid use of api"})
        return self.get_search_control()

    def fullmap(self):
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        search_display = False
        scan_display = False

        visibility_flags = {
            "accounts": not args.no_accounts,
            "locations": not args.no_locations,
            "scan_display": scan_display,
            "search_display": search_display,
            "fixed_display": True,
            "custom_css": args.custom_css,
            "custom_js": args.custom_js,
        }

        full_path = request.full_path

        map_lat = self.current_location[0]
        map_lng = self.current_location[1]

        # An unknown player keeps the default location of the map.
        account = Account.find(_int_or_none(request.args.get("playerid")))
        if account:
            map_lat = account["latitude"]
            map_lng = account["longitude"]

        return render_template(
            "map.html",
            lat=map_lat,
            lng=map_lng,
            gmaps_key=args.gmaps_key,
            map_provider=args.map_provider,
            lang="en",
            show=visibility_flags,
            mapname=args.mapname,
            account_name=account["username"] if account else None,
            full_path=str(full_path),
        )

    def settlementview(self):
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        map_lat = self.current_location[0]
        map_lng = self.current_location[1]

        # An unknown player keeps the default location of the map.
        account = Account.find(_int_or_none(request.args.get("playerid")))
        if account:
            map_lat = account["latitude"]
            map_lng = account["longitude"]

        return render_template(
            "settlements.html",
            lat=map_lat,
            lng=map_lng,
            gmaps_key=args.gmaps_key,
            lang="en",
            mapname=args.mapname,
            account_name=account["username"] if account else None,
        )

    def _ranking_page(self, template):
        """Render the rankings or leaderboard page, with the account of the playerid in the header."""
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        account = Account.find(_int_or_none(request.args.get("playerid")))

        return render_template(
            template,
            gmaps_key=args.gmaps_key,
            lang="en",
            mapname=args.mapname,
            account_name=account["username"] if account else None,
            editable=not args.map_only,
        )

    def claimableview(self):
        """The claimable locations page, opened from the settlements page, with the account of the playerid."""
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        account = Account.find(_int_or_none(request.args.get("playerid")))

        return render_template(
            "claimable.html",
            gmaps_key=args.gmaps_key,
            lang="en",
            mapname=args.mapname,
            account_name=account["username"] if account else None,
        )

    def raw_claimable(self):
        """The nearest locations to the castle of the playerid it can settle, for each gatherable commodity."""
        self.heartbeat[0] = now()
        player_id = _int_or_none(request.form.get("playerid")) or _int_or_none(request.args.get("playerid"))
        result = Location.get_claimable(player_id) if player_id else None
        log.info("Found the claimable locations of player %s: %s" % (player_id, result is not None))
        return jsonify({"timestamp": datetime.now(UTC).replace(tzinfo=None), "player_id": player_id, **(result or {})})

    def rankingsview(self):
        return self._ranking_page("rankings.html")

    @staticmethod
    def _admin_denied():
        """Return the response refusing a request to the admin page, or None when it has the admin password.

        HTTP basic authentication with any user name. Without admin-password in the config, there is no admin page.
        """
        password = get_args().admin_password
        if not password:
            abort(404)
        auth = request.authorization
        if auth and auth.type == "basic":
            if hmac.compare_digest((auth.password or "").encode(), password.encode()):
                return None
            log.warning("Wrong admin password from %s.", request.remote_addr)
            # Slows down guessing.
            time.sleep(1)
        return Response(
            "The admin password is required.", 401, {"WWW-Authenticate": 'Basic realm="Admin", charset="UTF-8"'}
        )

    def adminview(self):
        denied = self._admin_denied()
        if denied:
            return denied
        return render_template("admin.html", mapname=get_args().mapname)

    def raw_admin(self):
        denied = self._admin_denied()
        if denied:
            return denied
        return jsonify({"users": Account.get_admin_users()})

    def admin_delete(self):
        denied = self._admin_denied()
        if denied:
            return denied
        # The browser adds the password to the requests of other sites too, but those cannot send this header.
        if request.headers.get("X-Requested-With") != "XMLHttpRequest":
            return jsonify({"error": "Only the admin page can delete a user."}), 400
        player_id = _int_or_none(request.form.get("uuid"))
        if not player_id or not Account.delete_user(player_id):
            return jsonify({"error": "Unknown user."}), 404
        log.info("User %s deleted by the admin at %s.", player_id, request.remote_addr)
        return jsonify({"uuid": player_id})

    def leaderboardview(self):
        return self._ranking_page("leaderboard.html")

    def raw_rankings(self):
        self.heartbeat[0] = now()
        return jsonify({"areas": RankingArea.get_areas(), "editable": not get_args().map_only})

    def raw_leaderboard(self):
        self.heartbeat[0] = now()
        return jsonify(RankingEntry.get_leaderboard())

    def rankings_refresh(self):
        """Fetch the continents, countries and regions of the public API, at most once a minute."""
        now_date = datetime.now(UTC).replace(tzinfo=None)
        if self.ranking_areas_fetched and (now_date - self.ranking_areas_fetched).total_seconds() < 60:
            return jsonify({"error": "The areas were fetched less than a minute ago."}), 429
        self.ranking_areas_fetched = now_date
        result = self.fetch_ranking_areas()
        if result is None:
            return jsonify({"error": "The public API did not answer, try again later."}), 502
        return jsonify(result)

    def rankings_track(self):
        uuid = request.form.get("uuid", "")
        track = request.form.get("track") == "true"
        if uuid == RankingArea.WORLD_UUID and not track:
            return jsonify({"error": "The world ranking is always tracked."}), 400
        if not RankingArea.set_track(uuid, track):
            return jsonify({"error": f"Unknown area {uuid}."}), 404
        return jsonify({"uuid": uuid, "track": track})

    def herdview(self):
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        map_lat = self.current_location[0]
        map_lng = self.current_location[1]

        # An unknown player keeps the default location of the map.
        account = Account.find(_int_or_none(request.args.get("playerid")))
        if account:
            map_lat = account["latitude"]
            map_lng = account["longitude"]

        return render_template(
            "herds.html",
            lat=map_lat,
            lng=map_lng,
            gmaps_key=args.gmaps_key,
            lang="en",
            mapname=args.mapname,
            account_name=account["username"] if account else None,
        )

    def ruineview(self):
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        map_lat = self.current_location[0]
        map_lng = self.current_location[1]

        # An unknown player keeps the default location of the map.
        account = Account.find(_int_or_none(request.args.get("playerid")))
        if account:
            map_lat = account["latitude"]
            map_lng = account["longitude"]

        return render_template(
            "ruines.html",
            lat=map_lat,
            lng=map_lng,
            gmaps_key=args.gmaps_key,
            lang="en",
            mapname=args.mapname,
            account_name=account["username"] if account else None,
        )

    def raw_data(self):
        # Make sure fingerprint isn't blacklisted.
        fingerprint_blacklisted = any([fingerprints["no_referrer"](request), fingerprints["iPokeGo"](request)])

        if fingerprint_blacklisted:
            log.debug("User denied access: blacklisted fingerprint.")
            abort(403)

        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        d = {"timestamp": datetime.now(UTC).replace(tzinfo=None)}

        # Request time of previous request.
        if request.args.get("timestamp"):
            timestamp = int(request.args.get("timestamp"))
            timestamp -= 1000  # Overlap, for rounding errors.
        else:
            timestamp = 0

        sw_lat = request.args.get("swLat")
        sw_lng = request.args.get("swLng")
        ne_lat = request.args.get("neLat")
        ne_lng = request.args.get("neLng")

        o_sw_lat = request.args.get("oSwLat")
        o_sw_lng = request.args.get("oSwLng")
        o_ne_lat = request.args.get("oNeLat")
        o_ne_lng = request.args.get("oNeLng")

        lastslocs = request.args.get("lastslocs")
        lastaccounts = request.args.get("lastaccounts")
        lastlocations = request.args.get("lastlocations")

        # The player ids of the database are numbers: a playerid compared as the string of the query never matches
        # (the locations of the player were never "owned").
        playerid = _int_or_none(request.args.get("playerid"))

        if request.args.get("scanned", "true") == "true":
            d["lastslocs"] = request.args.get("scanned", "true")
        if request.args.get("accounts", "true") == "true":
            d["lastaccounts"] = request.args.get("accounts", "true")
        if request.args.get("locations", "true") == "true":
            d["lastlocations"] = request.args.get("locations", "true")

        # If old coords are not equal to current coords we have moved/zoomed! Compared as numbers, not as the
        # strings of the query.
        bounds = [_float_or_none(v) for v in (sw_lat, sw_lng, ne_lat, ne_lng)]
        old_bounds = [_float_or_none(v) for v in (o_sw_lat, o_sw_lng, o_ne_lat, o_ne_lng)]
        if None in bounds or None in old_bounds:
            new_area = True
        else:
            f_sw_lat, f_sw_lng, f_ne_lat, f_ne_lng = bounds
            f_o_sw_lat, f_o_sw_lng, f_o_ne_lat, f_o_ne_lng = old_bounds
            # Zoomed in (no new area uncovered) or not moved: only the locations scanned since the last request.
            new_area = not (
                f_o_sw_lat <= f_sw_lat and f_o_sw_lng <= f_sw_lng and f_o_ne_lat >= f_ne_lat and f_o_ne_lng >= f_ne_lng
            )

        # Pass current coords as old coords.
        d["oSwLat"] = sw_lat
        d["oSwLng"] = sw_lng
        d["oNeLat"] = ne_lat
        d["oNeLng"] = ne_lng

        if request.args.get("scanned", "true") == "true":
            if lastslocs != "true":
                d["scanned"] = ScannedLocation.get_recent(sw_lat, sw_lng, ne_lat, ne_lng)
            else:
                d["scanned"] = ScannedLocation.get_recent(sw_lat, sw_lng, ne_lat, ne_lng, timestamp=timestamp)
                if new_area:
                    d["scanned"] = d["scanned"] + ScannedLocation.get_recent(
                        sw_lat,
                        sw_lng,
                        ne_lat,
                        ne_lng,
                        o_sw_lat=o_sw_lat,
                        o_sw_lng=o_sw_lng,
                        o_ne_lat=o_ne_lat,
                        o_ne_lng=o_ne_lng,
                    )

        if request.args.get("accounts", "true") == "true" and not args.no_accounts:
            if lastaccounts != "true":
                d["accounts"] = Account.get_accounts(sw_lat, sw_lng, ne_lat, ne_lng, playerid)
            else:
                d["accounts"] = Account.get_accounts(sw_lat, sw_lng, ne_lat, ne_lng, playerid, timestamp=timestamp)
                if new_area:
                    d["accounts"].update(
                        Account.get_accounts(
                            sw_lat,
                            sw_lng,
                            ne_lat,
                            ne_lng,
                            playerid,
                            o_sw_lat=o_sw_lat,
                            o_sw_lng=o_sw_lng,
                            o_ne_lat=o_ne_lat,
                            o_ne_lng=o_ne_lng,
                        )
                    )

        if request.args.get("locations", "true") == "true" and not args.no_locations:
            # Exclude ids of Occupation IDS that are hidden.
            eids_locations = []
            request_eids = request.args.get("eids_locations")
            if request_eids:
                eids_locations = {int(i) for i in request_eids.split(",")}

            # Exclude ids of Land Type IDS that are hidden.
            eids_unclaimed = []
            request_eids_unclaimed = request.args.get("eids_unclaimed")
            if request_eids_unclaimed:
                eids_unclaimed = {int(i) for i in request_eids_unclaimed.split(",")}

            # Only show the unclaimed locations whose land type yields one of the selected commodities.
            include_unclaimed = None
            request_unclaimed_commodities = request.args.get("unclaimed_commodities")
            if request_unclaimed_commodities:
                commodity_ids = {int(i) for i in request_unclaimed_commodities.split(",")}
                include_unclaimed = LandTypeCommodity.get_land_type_ids(commodity_ids)

            if lastlocations != "true":
                d["locations"] = Location.get_locations(
                    sw_lat,
                    sw_lng,
                    ne_lat,
                    ne_lng,
                    playerid,
                    exclude=eids_locations,
                    exclude_unclaimed=eids_unclaimed,
                    include_unclaimed=include_unclaimed,
                )
            else:
                d["locations"] = Location.get_locations(
                    sw_lat,
                    sw_lng,
                    ne_lat,
                    ne_lng,
                    playerid,
                    exclude=eids_locations,
                    exclude_unclaimed=eids_unclaimed,
                    include_unclaimed=include_unclaimed,
                    timestamp=timestamp,
                )
                if new_area:
                    d["locations"].update(
                        Location.get_locations(
                            sw_lat,
                            sw_lng,
                            ne_lat,
                            ne_lng,
                            playerid,
                            exclude=eids_locations,
                            exclude_unclaimed=eids_unclaimed,
                            include_unclaimed=include_unclaimed,
                            o_sw_lat=o_sw_lat,
                            o_sw_lng=o_sw_lng,
                            o_ne_lat=o_ne_lat,
                            o_ne_lng=o_ne_lng,
                        )
                    )

        return jsonify(d)

    def raw_settlements(self):
        # log.info("Raw settlement request received")
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        playerid = request.form.get("playerid", "")

        d = {"timestamp": datetime.now(UTC).replace(tzinfo=None)}

        log.info(f"Loading the settlements with account {playerid}")

        settlement_dict = Settlement.get_settlements(playerid)

        log.info("Found %s settlements" % len(settlement_dict))

        d["settlements"] = []
        for udid, settlement in settlement_dict.items():
            d["settlements"].append(settlement)

        # The commodities a base commodity can be chosen from, and whether the page may change them.
        d["base_commodities"] = LandTypeCommodity.get_gatherable_commodities() if settlement_dict else []
        d["editable"] = not args.map_only

        return jsonify(d)

    def settlement_base_commodity(self):
        """Set or clear the base commodity of a settlement of the playerid, chosen on the settlements page."""
        player_id = _int_or_none(request.form.get("playerid"))
        uuid = _int_or_none(request.form.get("uuid"))
        commodity_id = _int_or_none(request.form.get("commodity_id"))
        if not player_id or not uuid:
            return jsonify({"error": "A playerid and a settlement are needed."}), 400
        if not Settlement.set_base_commodity(uuid, player_id, commodity_id):
            return jsonify({"error": f"Unknown settlement {uuid} of player {player_id} or commodity {commodity_id}."}), 404
        return jsonify({"uuid": uuid, "base_commodity_id": commodity_id})

    def raw_herds(self):
        # log.info("Raw herd request received")
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        playerid = request.form.get("playerid", "")

        d = {"timestamp": datetime.now(UTC).replace(tzinfo=None)}

        # Gentle states to return, comma separated: done, notdone, unknown. Absent returns every state.
        gentle_states = None
        request_gentle_states = request.form.get("gentle_states")
        if request_gentle_states is not None:
            gentle_states = {s for s in request_gentle_states.split(",") if s}

        log.info(f"Loading the herds with account {playerid}")

        herd_dict = Location.get_herds(playerid, gentle_states=gentle_states)

        log.info("Found %s herds" % len(herd_dict))

        d["herds"] = []
        for udid, herd in herd_dict.items():
            d["herds"].append(herd)

        return jsonify(d)

    def raw_ruines(self):
        # log.info("Raw ruine request received")
        self.heartbeat[0] = now()
        args = get_args()
        if args.on_demand_timeout > 0:
            self.control_flags["on_demand"].clear()

        playerid = request.form.get("playerid", "")

        d = {"timestamp": datetime.now(UTC).replace(tzinfo=None)}

        # Excavation states to return, comma separated: done, notdone, unknown. Absent returns every state.
        excavate_states = None
        request_excavate_states = request.form.get("excavate_states")
        if request_excavate_states is not None:
            excavate_states = {s for s in request_excavate_states.split(",") if s}

        log.info(f"Loading the ruines with account {playerid}")

        ruine_dict = Location.get_ruines(playerid, excavate_states=excavate_states)

        log.info("Found %s ruines" % len(ruine_dict))

        d["ruines"] = []
        for udid, ruine in ruine_dict.items():
            d["ruines"].append(ruine)

        return jsonify(d)

    def get_commodities(self):
        """The commodities that can be gathered on land, with the land types that yield them."""
        return jsonify(LandTypeCommodity.get_gatherable_commodities())

    def get_accountdata(self):
        uuid = request.args.get("id")
        account = Account.get_by_id(uuid)

        return jsonify(account)

    def get_locationdata(self):
        account = request.args.get("account", "")
        playerid = request.args.get("playerid", "")
        if playerid and not account:
            account_db = Account.get_by_id(playerid)
            if account_db:
                account = account_db["username"]
        uuid = request.args.get("id")
        location = Location.get_by_id(uuid, account)

        return jsonify(location)


class CustomJSONProvider(DefaultJSONProvider):
    # Sorting the keys of every location of a large area costs time and the map does not need it.
    sort_keys = False

    @staticmethod
    def default(obj):
        try:
            if isinstance(obj, datetime):
                if obj.utcoffset() is not None:
                    obj = obj - obj.utcoffset()
                millis = int(calendar.timegm(obj.timetuple()) * 1000 + obj.microsecond / 1000)
                return millis
            iterable = iter(obj)
        except TypeError:
            pass
        else:
            return list(iterable)
        return DefaultJSONProvider.default(obj)
