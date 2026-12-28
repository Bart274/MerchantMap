import logging
import math
import sys
import gc
import time
import peewee

from functools import reduce, wraps

from peewee import (
    Check,
    SmallIntegerField,
    IntegerField,
    CharField,
    DoubleField,
    BooleanField,
    DateTimeField,
)
from playhouse.flask_utils import FlaskDB
from playhouse.migrate import migrate, MySQLMigrator
import datetime
from cachetools import TTLCache
from timeit import default_timer

from merchant.utils import get_args, cellid, date_secs, distance_m
from merchant.transform import transform_from_wgs_to_gcj


log = logging.getLogger(__name__)

args = get_args()
flaskDb = FlaskDB()
cache = TTLCache(maxsize=100, ttl=60 * 5)


def gc_paused(func):
    """Run func with the garbage collector paused, and restore its previous state even when func returns early or
    raises."""

    @wraps(func)
    def wrapper(*func_args, **func_kwargs):
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            return func(*func_args, **func_kwargs)
        finally:
            if was_enabled:
                gc.enable()

    return wrapper


db_schema_version = 8

LOCATION_OFFSET = 4

# The settlement_type_id of a castle among the settlements of a realm.
SETTLEMENT_TYPE_CASTLE = 27
# The game refuses to settle a location when it is within this many degrees of one of the player's settlements on
# both axes (canClaimLocation in the app). The grid has 0.001 degree cells: at least 2 cells must lie between them.
CLAIM_MIN_DEGREES = 0.0025
# The claimable locations searched for each commodity around the castle, and around the player: the distinct ones
# of both are shown.
CLAIMABLE_PER_COMMODITY = 3
# The radii in km around the castle and around the player searched for claimable locations, one after the other while a
# commodity has fewer than CLAIMABLE_PER_COMMODITY locations. A lower yield is only searched after the last one.
CLAIMABLE_SEARCH_KM = (2, 5, 11, 22, 50, 100)
# The km in one degree of latitude, and of longitude at the equator.
KM_PER_DEGREE = 111.32

# a = arid
# c = cold
# d = desert
# f = flat
# h = hill
# m = mountain
# t = tropical
# w = wet

LAND_TYPE_NAMES = {
    # Flat
    1: "Plains",
    2: "Floodplains",
    3: "Woods",
    4: "Moorland",
    5: "River",
    6: "Forest",
    7: "Scrubland",
    8: "Swamp",
    # Arid
    9: "Prairie",
    10: "Volcano",
    11: "Savannah",
    12: "Steppe",
    13: "Dunes",
    14: "Salt Flats",
    15: "Canyon",
    16: "Rocks",
    # Desert
    17: "Oasis",
    18: "Desert",
    19: "Salt Flats",
    20: "Plateau",
    21: "Savannah",
    22: "Dunes",
    23: "Scrubland",
    24: "Steppe",
    # Tropical
    25: "Rainforest",
    26: "Jungle",
    27: "Extinct Volcano",
    28: "Forested Hills",
    29: "River",
    30: "Forest",
    31: "Bushes",
    32: "Lake",
    # Wet
    33: "Wetland",
    34: "Delta",
    35: "Marsh",
    36: "Tundra",
    37: "Lake",
    38: "Moorland",
    39: "Bushes",
    40: "Swamp",
    # Cold
    41: "Arctic Tundra",
    42: "Glacier",
    43: "Dark Forest",
    44: "Mountain",
    45: "Marsh",
    46: "Tundra",
    47: "River",
    48: "Taiga",
    # Hills
    49: "Hills",
    50: "Rocky Plains",
    51: "Dark Forest",
    52: "Forested Hills",
    53: "River",
    54: "Woods",
    55: "Waterfall",
    56: "Taiga",
    # Mountain
    57: "Caves",
    58: "Peaks",
    59: "Rocks",
    60: "Canyon",
    61: "Extinct Volcano",
    62: "Waterfall",
    63: "Mountain",
    64: "Plateau",
}


# Reduction of CharField to fit max length inside 767 bytes for utf8mb4 charset
class Utf8mb4CharField(peewee.CharField):
    def __init__(self, max_length=191, *args, **kwargs):
        self.max_length = max_length
        super(CharField, self).__init__(*args, **kwargs)


class UBigIntegerField(peewee.BigIntegerField):
    field_type = "bigint unsigned"


class LongTextField(peewee.TextField):
    field_type = "LONGTEXT"


def init_database(app):
    log.info("Connecting to MySQL database on {}:{}...".format(args.db_host, args.db_port))
    db = peewee.MySQLDatabase(
        args.db_name, user=args.db_user, password=args.db_pass, host=args.db_host, port=args.db_port, charset="utf8mb4"
    )
    db.connect()

    # Using internal method as the other way would be using internal var, we
    # could use initializer but db is initialized later
    flaskDb._load_database(app, db)
    if app is not None:
        flaskDb._register_handlers(app)
    return db


class BaseModel(flaskDb.Model):

    @classmethod
    def database(cls):
        return cls._meta.database

    @classmethod
    def get_all(cls):
        return [m for m in cls.select().dicts()]


class LatLongModel(BaseModel):

    @classmethod
    def get_all(cls):
        results = [m for m in cls.select().dicts()]
        if args.china:
            for result in results:
                result["latitude"], result["longitude"] = transform_from_wgs_to_gcj(
                    result["latitude"], result["longitude"]
                )
        return results


class Account(LatLongModel):
    uuid = IntegerField(primary_key=True, index=True)
    username = Utf8mb4CharField(max_length=100, default="")
    latitude = DoubleField()
    longitude = DoubleField()
    call_title = Utf8mb4CharField(max_length=250, default="")
    last_scanned = DateTimeField(index=True)
    last_ip = Utf8mb4CharField()

    @staticmethod
    def get_by_id(account_id):
        with Account.database():
            query = Account.select().where(Account.uuid == account_id).dicts()

            result = (
                query[0]
                if query
                else {
                    "uuid": account_id,
                    "username": "",
                    "latitude": 0,
                    "longitude": 0,
                    "call_title": "",
                }
            )

        result["sprite"] = "static/images/markers/player.webp"

        return result

    @staticmethod
    def get_by_ip(ip):
        try:
            with Account.database():
                query = Account.select().where(Account.last_ip == ip).dicts().order_by(Account.last_scanned.desc())

                result = query[0] if query else None
        except Account.DoesNotExist:
            result = None

        return result

    @staticmethod
    def find(player_id):
        """Return the account of player_id, or None when it is not known (get_by_id returns a placeholder then)."""
        if not player_id:
            return None
        with Account.database():
            return Account.select().where(Account.uuid == player_id).dicts().first()

    @staticmethod
    def get_by_username(username):
        try:
            with Account.database():
                query = (
                    Account.select().where(Account.username == username).dicts().order_by(Account.last_scanned.desc())
                )

                result = query[0] if query else None
        except Account.DoesNotExist:
            result = None

        return result

    @staticmethod
    @gc_paused
    def get_accounts(
        sw_lat,
        sw_lng,
        ne_lat,
        ne_lng,
        playerid,
        timestamp=0,
        o_sw_lat=None,
        o_sw_lng=None,
        o_ne_lat=None,
        o_ne_lng=None,
    ):
        query = Account.select()

        if not (sw_lat and sw_lng and ne_lat and ne_lng):
            query = query.dicts()
        elif timestamp > 0:
            query = query.where(
                (Account.last_scanned > datetime.datetime.fromtimestamp(timestamp / 1000, datetime.UTC).replace(tzinfo=None))
                & (Account.latitude >= sw_lat)
                & (Account.longitude >= sw_lng)
                & (Account.latitude <= ne_lat)
                & (Account.longitude <= ne_lng)
            ).dicts()
        elif o_sw_lat and o_sw_lng and o_ne_lat and o_ne_lng:
            query = query.where(
                (
                    (Account.latitude >= sw_lat)
                    & (Account.longitude >= sw_lng)
                    & (Account.latitude <= ne_lat)
                    & (Account.longitude <= ne_lng)
                )
                & ~(
                    (Account.latitude >= o_sw_lat)
                    & (Account.longitude >= o_sw_lng)
                    & (Account.latitude <= o_ne_lat)
                    & (Account.longitude <= o_ne_lng)
                )
            ).dicts()
        else:
            query = query.where(
                (Account.latitude >= sw_lat)
                & (Account.longitude >= sw_lng)
                & (Account.latitude <= ne_lat)
                & (Account.longitude <= ne_lng)
            ).dicts()

        accounts = {}

        accountfound = False
        if not playerid:
            accountfound = True

        for b in query:
            if args.china:
                b["latitude"], b["longitude"] = transform_from_wgs_to_gcj(b["latitude"], b["longitude"])
            b["latitude"] = round(b["latitude"], 5)
            b["longitude"] = round(b["longitude"], 5)

            b["sprite"] = "static/images/markers/player.webp"

            accounts[b["uuid"]] = b

            if playerid and b["uuid"] == playerid:
                accountfound = True

        if not accountfound:
            try:
                result = Account.select().where(Account.uuid == playerid).dicts()
                for b in result:
                    if args.china:
                        b["latitude"], b["longitude"] = transform_from_wgs_to_gcj(b["latitude"], b["longitude"])
                    b["latitude"] = round(b["latitude"], 5)
                    b["longitude"] = round(b["longitude"], 5)
                    b["sprite"] = "static/images/markers/player.webp"

                    accounts[b["uuid"]] = b
            except Account.DoesNotExist:
                pass

        return accounts

    @staticmethod
    def get_admin_users():
        """Return the users of the map for the admin page, the last seen first."""
        with Account.database():
            users = list(
                Account.select(
                    Account.uuid, Account.username, Account.call_title, Account.last_scanned, Account.last_ip
                )
                .order_by(Account.last_scanned.desc())
                .dicts()
            )
            settlement_counts = dict(
                Settlement.select(Settlement.player_id, peewee.fn.COUNT(Settlement.uuid))
                .group_by(Settlement.player_id)
                .tuples()
            )
        for user in users:
            user["settlements"] = settlement_counts.get(user["uuid"], 0)
        return users

    @staticmethod
    def delete_user(player_id):
        """Delete the account of player_id with its location actions, settlements and ranking positions. Return
        whether the account existed."""
        with Account.database():
            with Account.database().atomic():
                deleted = Account.delete().where(Account.uuid == player_id).execute()
                if deleted:
                    for model in (LocationAction, Settlement, RankingEntry):
                        model.delete().where(model.player_id == player_id).execute()
        return deleted > 0

    @staticmethod
    def get_all_accounts():
        with Account.database():
            query = Account.select().dicts()

        return list(query)


class Location(LatLongModel):
    uuid = IntegerField(primary_key=True, index=True)
    latitude = DoubleField()
    longitude = DoubleField()
    land_type_id = IntegerField(default=0)
    land_type_name = CharField(default="", max_length=100, null=True)
    land_type_image = CharField(default="", max_length=100, null=True)
    district_id = IntegerField(default=0)
    occupation_id = IntegerField(default=0, null=True)
    yield_modifier = DoubleField(default=0, null=True)
    player_id = IntegerField(default=0, null=True)
    player_name = CharField(default="", max_length=100, null=True)
    name = CharField(default="", max_length=100, null=True)
    has_treasure = BooleanField(default=False)
    newly_created = BooleanField(default=False)
    population = IntegerField(default=0, null=True)
    player_relation = DoubleField(default=0, null=True)
    gentle_possible = BooleanField(default=False, null=True)
    excavate_possible = BooleanField(default=False, null=True)
    last_scanned = DateTimeField(index=True)

    class Meta:
        indexes = ((("latitude", "longitude"), False),)

    @staticmethod
    def _result_to_land_type_name(location_dict):
        land_type_name = location_dict["land_type_name"]
        if not land_type_name and location_dict["land_type_id"] in LAND_TYPE_NAMES:
            land_type_name = LAND_TYPE_NAMES[location_dict["land_type_id"]]
        return land_type_name

    @staticmethod
    def _result_to_sprite(location_dict):
        sprite = f"static/images/markers/tiles/{location_dict['land_type_id']}.webp"

        if location_dict["occupation_id"]:
            sprite = f"static/images/markers/occupiers/{location_dict['occupation_id']}.webp"

        return sprite

    @staticmethod
    def _coords_offset(location_dict):
        latitude = location_dict["latitude"]
        longitude = location_dict["longitude"]
        latitude += 5 * pow(10, -1 * LOCATION_OFFSET)
        longitude += 5 * pow(10, -1 * LOCATION_OFFSET)
        latitude = round(latitude, 5)
        longitude = round(longitude, 5)
        return latitude, longitude

    @staticmethod
    def _inverse_coords_offset(location_dict):
        latitude = location_dict["latitude"]
        longitude = location_dict["longitude"]
        latitude -= 5 * pow(10, -1 * LOCATION_OFFSET)
        longitude -= 5 * pow(10, -1 * LOCATION_OFFSET)
        latitude = round(latitude, 5)
        longitude = round(longitude, 5)
        return latitude, longitude

    @staticmethod
    @gc_paused
    def _get_locations_with_occupation(
        player_id, min_occupation_id=0, max_occupation_id=9999, action_field=None, action_states=None
    ):
        """Return the locations with an occupation in the range, keyed by location uuid.

        action_states limits the result to locations whose state for the action_field of player_id is in it: "done",
        "notdone" or "unknown" (no action known). None returns every state.
        """
        if action_field and action_states is not None and not action_states:
            return {}

        query = (
            Location.select()
            .where((Location.occupation_id >= min_occupation_id) & (Location.occupation_id <= max_occupation_id))
            .dicts()
        )

        locations = {}

        account_uuid = None
        acc_lat = 0
        acc_lng = 0
        if player_id:
            account_res = Account.get_by_id(player_id)
            if account_res is not None:
                account_uuid = player_id
                acc_lat = account_res.get("latitude", 0)
                acc_lng = account_res.get("longitude", 0)

        if not account_uuid:
            return locations

        location_uuids = []
        for b in query:
            location_uuids.append(b["uuid"])

        db_location_actions = (
            LocationAction.select()
            .where(LocationAction.location_id << location_uuids)
            .where(LocationAction.player_id == account_uuid)
            .distinct()
            .dicts()
        )
        location_actions = {}
        for b in db_location_actions:
            location_actions[b["location_id"]] = b

        for b in query:
            b["actions_known"] = b["uuid"] in location_actions
            b["actions"] = location_actions.get(
                b["uuid"],
                {
                    "gentle_done": False,
                    "excavate_done": False,
                },
            )

            # Filter before the costly work below.
            if action_field and action_states is not None:
                if not b["actions_known"]:
                    action_state = "unknown"
                elif b["actions"][action_field]:
                    action_state = "done"
                else:
                    action_state = "notdone"
                if action_state not in action_states:
                    continue

            if args.china:
                b["latitude"], b["longitude"] = transform_from_wgs_to_gcj(b["latitude"], b["longitude"])
            b["latitude"] = round(b["latitude"], 5)
            b["longitude"] = round(b["longitude"], 5)

            latitude, longitude = Location._coords_offset(b)
            b["latitude"] = latitude
            b["longitude"] = longitude

            b["sprite"] = Location._result_to_sprite(b)
            b["land_type_name"] = Location._result_to_land_type_name(b)

            if b["occupation_id"] == 20:
                b["name"] = "Donkeys"
            elif b["occupation_id"] == 21:
                b["name"] = "Horses"
            elif b["occupation_id"] == 22:
                b["name"] = "Camels"
            elif b["occupation_id"] == 23:
                b["name"] = "Elephants"
            elif b["occupation_id"] == 30:
                b["name"] = "Pyramids"
            elif b["occupation_id"] == 31:
                b["name"] = "Abandoned Cavern"
            elif b["occupation_id"] == 32:
                b["name"] = "Frozen Mammoth"
            elif b["occupation_id"] == 33:
                b["name"] = "Tomb"
            elif b["occupation_id"] == 34:
                b["name"] = "Ruined Temple"
            elif b["occupation_id"] == 35:
                b["name"] = "Ruined Treasury"
            elif b["occupation_id"] == 36:
                b["name"] = "Shipwreck"
            elif b["occupation_id"] == 37:
                b["name"] = "Standing Stones"

            distance = distance_m(acc_lat, acc_lng, b["latitude"], b["longitude"])
            b["distance"] = distance

            locations[b["uuid"]] = b

        return locations

    @staticmethod
    def get_herds(player_id, gentle_states=None):
        return Location._get_locations_with_occupation(player_id, 20, 23, "gentle_done", gentle_states)

    @staticmethod
    def get_ruines(player_id, excavate_states=None):
        return Location._get_locations_with_occupation(player_id, 30, 37, "excavate_done", excavate_states)

    @staticmethod
    @gc_paused
    def get_settlements(player_id):
        query = Location.select().where(Location.player_id == player_id).dicts()

        locations = {}

        account_uuid = None
        acc_lat = 0
        acc_lng = 0
        if player_id:
            account_res = Account.get_by_id(player_id)
            if account_res is not None:
                account_uuid = player_id
                acc_lat = account_res.get("latitude", 0)
                acc_lng = account_res.get("longitude", 0)

        if not account_uuid:
            return locations

        location_uuids = []
        for b in query:
            location_uuids.append(b["uuid"])

        for b in query:
            if args.china:
                b["latitude"], b["longitude"] = transform_from_wgs_to_gcj(b["latitude"], b["longitude"])
            b["latitude"] = round(b["latitude"], 5)
            b["longitude"] = round(b["longitude"], 5)

            latitude, longitude = Location._coords_offset(b)
            b["latitude"] = latitude
            b["longitude"] = longitude

            b["sprite"] = Location._result_to_sprite(b)
            b["land_type_name"] = Location._result_to_land_type_name(b)

            distance = distance_m(acc_lat, acc_lng, b["latitude"], b["longitude"])
            b["distance"] = distance

            locations[b["uuid"]] = b

        return locations

    @staticmethod
    def get_by_id(location_id, account):
        try:
            result = Location.select().where(Location.uuid == location_id).dicts().get()
        except Location.DoesNotExist:
            return None

        account_uuid = None
        if account:
            account_res = Account.get_by_username(account)
            if account_res is not None:
                account_uuid = account_res["uuid"]

        if result:
            owned_map_user = False
            if account_uuid and result["player_id"] == account_uuid:
                owned_map_user = True
            result["owned"] = owned_map_user

            result["sprite"] = Location._result_to_sprite(result)
            result["land_type_name"] = Location._result_to_land_type_name(result)

            latitude, longitude = Location._coords_offset(result)
            result["latitude"] = latitude
            result["longitude"] = longitude

        return result

    @staticmethod
    @gc_paused
    def get_locations(
        sw_lat,
        sw_lng,
        ne_lat,
        ne_lng,
        playerid,
        exclude=None,
        exclude_unclaimed=None,
        include_unclaimed=None,
        timestamp=0,
        o_sw_lat=None,
        o_sw_lng=None,
        o_ne_lat=None,
        o_ne_lng=None,
    ):
        """Return the locations in the bounds, keyed by uuid, with only the fields the map uses.

        include_unclaimed, when not None, is the set of the land types of the unclaimed locations to show: the
        others are hidden, all of them when it is empty.
        """
        query = Location.select(*MAP_LOCATION_FIELDS)

        # A claimed location is hidden when its occupier is in exclude. An unclaimed one (occupier 0) is hidden when
        # occupier 0 is in exclude, or else when its land type is in exclude_unclaimed or not in include_unclaimed.
        exclude = set(exclude or [])
        exclude_unclaimed = set(exclude_unclaimed or [])
        if include_unclaimed is not None:
            include_unclaimed = set(include_unclaimed) - exclude_unclaimed
        if 0 in exclude or not (exclude_unclaimed or include_unclaimed is not None):
            if exclude:
                query = query.where(Location.occupation_id.not_in(list(exclude)))
        else:
            claimed = Location.occupation_id != 0
            if exclude:
                claimed = claimed & Location.occupation_id.not_in(list(exclude))
            if include_unclaimed is not None:
                if include_unclaimed:
                    unclaimed = (Location.occupation_id == 0) & Location.land_type_id.in_(list(include_unclaimed))
                    query = query.where(claimed | unclaimed)
                else:
                    query = query.where(claimed)
            else:
                unclaimed = (Location.occupation_id == 0) & Location.land_type_id.not_in(list(exclude_unclaimed))
                query = query.where(claimed | unclaimed)

        if not (sw_lat and sw_lng and ne_lat and ne_lng):
            query = query.dicts()
        elif timestamp > 0:
            query = query.where(
                (Location.last_scanned > datetime.datetime.fromtimestamp(timestamp / 1000, datetime.UTC).replace(tzinfo=None))
                & (Location.latitude >= sw_lat)
                & (Location.longitude >= sw_lng)
                & (Location.latitude <= ne_lat)
                & (Location.longitude <= ne_lng)
            ).dicts()
        elif o_sw_lat and o_sw_lng and o_ne_lat and o_ne_lng:
            query = query.where(
                (
                    (Location.latitude >= sw_lat)
                    & (Location.longitude >= sw_lng)
                    & (Location.latitude <= ne_lat)
                    & (Location.longitude <= ne_lng)
                )
                & ~(
                    (Location.latitude >= o_sw_lat)
                    & (Location.longitude >= o_sw_lng)
                    & (Location.latitude <= o_ne_lat)
                    & (Location.longitude <= o_ne_lng)
                )
            ).dicts()
        else:
            query = query.where(
                (Location.latitude >= sw_lat)
                & (Location.longitude >= sw_lng)
                & (Location.latitude <= ne_lat)
                & (Location.longitude <= ne_lng)
            ).dicts()

        locations = {}

        for b in query:
            if args.china:
                b["latitude"], b["longitude"] = transform_from_wgs_to_gcj(b["latitude"], b["longitude"])
            b["latitude"] = round(b["latitude"], 5)
            b["longitude"] = round(b["longitude"], 5)

            latitude, longitude = Location._coords_offset(b)
            b["latitude"] = latitude
            b["longitude"] = longitude

            owned_map_user = False
            if playerid and b["player_id"] == playerid:
                owned_map_user = True
            b["owned"] = owned_map_user

            b["sprite"] = Location._result_to_sprite(b)
            b["land_type_name"] = Location._result_to_land_type_name(b)

            locations[b["uuid"]] = b

        return locations

    @staticmethod
    def _claimable_candidates(center_lat, center_lng, settlement_locations, land_type_ids, half_side, half_side_lng):
        """Return the unclaimed locations of land_type_ids within half_side degrees of the center in latitude and
        half_side_lng in longitude that the player can settle (see CLAIM_MIN_DEGREES), nearest
        first, with their distance in meters from the center."""
        with Location.database():
            query = list(
                Location.select(
                    Location.uuid,
                    Location.latitude,
                    Location.longitude,
                    Location.land_type_id,
                    Location.land_type_name,
                    Location.occupation_id,
                    Location.last_scanned,
                )
                .where(
                    (Location.occupation_id == 0)
                    & Location.land_type_id.in_(list(land_type_ids))
                    & (Location.latitude >= center_lat - half_side)
                    & (Location.latitude <= center_lat + half_side)
                    & (Location.longitude >= center_lng - half_side_lng)
                    & (Location.longitude <= center_lng + half_side_lng)
                )
                .dicts()
            )
        candidates = []
        for location in query:
            if any(
                abs(location["latitude"] - settled["latitude"]) <= CLAIM_MIN_DEGREES
                and abs(location["longitude"] - settled["longitude"]) <= CLAIM_MIN_DEGREES
                for settled in settlement_locations
            ):
                continue
            location["latitude"], location["longitude"] = Location._coords_offset(location)
            location["distance"] = distance_m(center_lat, center_lng, location["latitude"], location["longitude"])
            candidates.append(location)
        candidates.sort(key=lambda location: location["distance"])
        return candidates

    @staticmethod
    def _search_box(center_lat, radius_km):
        """Return half the side, in degrees of latitude and of longitude, of the box around radius_km."""
        half_side = radius_km / KM_PER_DEGREE
        return half_side, half_side / max(math.cos(math.radians(center_lat)), 0.01)

    @staticmethod
    def _unclaimed_land_type_ids(center_lat, center_lng, radius_km):
        """Return the ids of the land types with an unclaimed location in the box of radius_km around the center."""
        half_side, half_side_lng = Location._search_box(center_lat, radius_km)
        with Location.database():
            query = (
                Location.select(Location.land_type_id)
                .where(
                    (Location.occupation_id == 0)
                    & (Location.latitude >= center_lat - half_side)
                    & (Location.latitude <= center_lat + half_side)
                    & (Location.longitude >= center_lng - half_side_lng)
                    & (Location.longitude <= center_lng + half_side_lng)
                )
                .distinct()
                .tuples()
            )
            return {land_type_id for (land_type_id,) in query}

    @staticmethod
    def _nearest_claimable(center_lat, center_lng, settlement_locations, commodities, yields):
        """Return, by commodity id, the CLAIMABLE_PER_COMMODITY locations around the center the player can settle, with
        their distance in meters from the center, and the km searched around the center for them.

        The locations of the land types with the highest yield of the commodity come first, the nearest first. Those
        of the next lower yield are only searched for the locations still missing after all of CLAIMABLE_SEARCH_KM,
        and so on. yields holds the yield of the (land_type_id, commodity_id) pairs gathered.
        """
        nearest = {commodity["id"]: [] for commodity in commodities}
        search_km = dict.fromkeys(nearest, CLAIMABLE_SEARCH_KM[-1])

        # The land types of each commodity by yield, the lowest first as they are popped from the end. Those without
        # any location in the widest search are left out, so no search is spent on them.
        available = Location._unclaimed_land_type_ids(center_lat, center_lng, CLAIMABLE_SEARCH_KM[-1])
        levels = {commodity_id: {} for commodity_id in nearest}
        for (land_type_id, commodity_id), base_yield in yields.items():
            if commodity_id in levels and land_type_id in available:
                levels[commodity_id].setdefault(base_yield, set()).add(land_type_id)
        levels = {
            commodity_id: [land_type_ids for _yield, land_type_ids in sorted(by_yield.items(), key=lambda i: i[0])]
            for commodity_id, by_yield in levels.items()
        }

        while True:
            # The next yield of every commodity still short of locations: searched together, wider and wider.
            searched = {
                commodity_id: commodity_levels.pop()
                for commodity_id, commodity_levels in levels.items()
                if commodity_levels and len(nearest[commodity_id]) < CLAIMABLE_PER_COMMODITY
            }
            if not searched:
                break
            for radius_km in CLAIMABLE_SEARCH_KM:
                candidates = [
                    location
                    for location in Location._claimable_candidates(
                        center_lat,
                        center_lng,
                        settlement_locations,
                        set().union(*searched.values()),
                        *Location._search_box(center_lat, radius_km),
                    )
                    if location["distance"] <= radius_km * 1000
                ]
                for commodity_id, land_type_ids in list(searched.items()):
                    missing = CLAIMABLE_PER_COMMODITY - len(nearest[commodity_id])
                    found = [location for location in candidates if location["land_type_id"] in land_type_ids][:missing]
                    if len(found) == missing or radius_km == CLAIMABLE_SEARCH_KM[-1]:
                        nearest[commodity_id] += found
                        del searched[commodity_id]
                if not searched:
                    break
        return nearest, search_km

    @staticmethod
    def get_claimable(player_id):
        """Return the locations the player can settle, for each commodity gathered on a land type: the distinct
        locations among the CLAIMABLE_PER_COMMODITY nearest to the castle of the player and the
        CLAIMABLE_PER_COMMODITY nearest to its current position; None when the player is unknown. Those of the land
        types with the highest yield of the commodity go first: a lower yield only fills the places left (see
        _nearest_claimable). The best_yield of a commodity is its highest one on any land type, and is_best_yield tells
        whether a location has it.

        A location is claimable when it is unclaimed (occupation 0) and not within CLAIM_MIN_DEGREES of one of the
        player's settlements. Each carries the base yield of the commodity on its land type and its distance in meters
        from the castle and from the player, and near lists the centers it is among the nearest to for the commodity:
        "castle", "player" or both. A commodity is owned when it is the base commodity of one of the player's
        settlements, as set on the settlements page. centers lists the positions searched around, "castle" and
        "player", and only those known: the castle and the current position of the player can each be missing. The
        search_km of a commodity gives, by center, the km searched around it.
        """
        account = Account.find(player_id)
        if account is None:
            return None
        with Settlement.database():
            settlements = list(
                Settlement.select(
                    Settlement.uuid,
                    Settlement.name,
                    Settlement.settlement_type_id,
                    Settlement.location_id,
                    Settlement.base_commodity_id,
                )
                .where(Settlement.player_id == account["uuid"])
                .dicts()
            )
            settlement_locations = {
                location["uuid"]: location
                for location in Location.select(Location.uuid, Location.latitude, Location.longitude)
                .where(Location.uuid << ([s["location_id"] for s in settlements] or [0]))
                .dicts()
            }
        castle_settlement = next(
            (
                s
                for s in settlements
                if s["settlement_type_id"] == SETTLEMENT_TYPE_CASTLE and s["location_id"] in settlement_locations
            ),
            None,
        )

        owned = {s["base_commodity_id"] for s in settlements if s["base_commodity_id"]}

        commodities = LandTypeCommodity.get_gatherable_commodities()
        for commodity in commodities:
            commodity["owned"] = commodity["id"] in owned
            commodity["locations"] = []
            commodity["search_km"] = {}
        result = {"castle": None, "centers": [], "commodities": commodities}
        has_position = bool(account["latitude"] or account["longitude"])
        centers = []
        if castle_settlement is not None:
            castle_location = settlement_locations[castle_settlement["location_id"]]
            castle_lat, castle_lng = Location._coords_offset(castle_location)
            centers.append(("castle", castle_lat, castle_lng))
            result["castle"] = {
                "name": castle_settlement["name"],
                "latitude": castle_lat,
                "longitude": castle_lng,
                "distance_player": (
                    distance_m(account["latitude"], account["longitude"], castle_lat, castle_lng)
                    if has_position
                    else None
                ),
            }
        if has_position:
            centers.append(("player", account["latitude"], account["longitude"]))
        result["centers"] = [center for center, _lat, _lng in centers]
        if not centers:
            return result

        with LandTypeCommodity.database():
            yields = {
                (row["land_type_id"], row["commodity_id"]): row["yield_percentage"]
                for row in LandTypeCommodity.select().dicts()
            }
        if not yields:
            return result
        for commodity in commodities:
            commodity["best_yield"] = max(yields[(land_type_id, commodity["id"])] for land_type_id in commodity["land_type_ids"])

        # The locations around the castle come first, then those around the player not among them. near
        # gives, by commodity and location, the centers the location is among the nearest of: a location can be near
        # the castle for one commodity and only near the player for another.
        shown = {}
        near = {commodity["id"]: {} for commodity in commodities}
        for center, center_lat, center_lng in centers:
            nearest, search_km = Location._nearest_claimable(
                center_lat, center_lng, list(settlement_locations.values()), commodities, yields
            )
            for commodity in commodities:
                commodity["search_km"][center] = search_km[commodity["id"]]
                commodity_near = near[commodity["id"]]
                for location in nearest[commodity["id"]]:
                    if location["uuid"] not in commodity_near:
                        # One dict per location, whichever search found it first, so it is completed only once below.
                        commodity["locations"].append(shown.setdefault(location["uuid"], location))
                    commodity_near.setdefault(location["uuid"], []).append(center)

        for location in shown.values():
            del location["distance"]
            location["distance_castle"] = (
                distance_m(castle_lat, castle_lng, location["latitude"], location["longitude"])
                if result["castle"]
                else None
            )
            location["distance_player"] = (
                distance_m(account["latitude"], account["longitude"], location["latitude"], location["longitude"])
                if has_position
                else None
            )
            location["land_type_name"] = Location._result_to_land_type_name(location)
            location["sprite"] = Location._result_to_sprite(location)
            if args.china:
                location["latitude"], location["longitude"] = transform_from_wgs_to_gcj(
                    location["latitude"], location["longitude"]
                )
            location["latitude"] = round(location["latitude"], 5)
            location["longitude"] = round(location["longitude"], 5)

        # A location can be among the nearest of several commodities: each gets its own row with its base yield.
        for commodity in commodities:
            rows = []
            for location in commodity["locations"]:
                row = dict(location)
                row["base_yield"] = yields[(location["land_type_id"], commodity["id"])]
                row["is_best_yield"] = row["base_yield"] == commodity["best_yield"]
                row["near"] = near[commodity["id"]][location["uuid"]]
                rows.append(row)
            commodity["locations"] = sorted(rows, key=lambda row: -row["base_yield"])
        if args.china and result["castle"]:
            result["castle"]["latitude"], result["castle"]["longitude"] = transform_from_wgs_to_gcj(
                result["castle"]["latitude"], result["castle"]["longitude"]
            )
        return result


# The fields of a location the map uses (markers, filters and labels).
MAP_LOCATION_FIELDS = (
    Location.uuid,
    Location.latitude,
    Location.longitude,
    Location.land_type_id,
    Location.land_type_name,
    Location.district_id,
    Location.occupation_id,
    Location.player_id,
    Location.player_name,
    Location.name,
    Location.last_scanned,
)


class LocationAction(LatLongModel):
    uuid = CharField(primary_key=True, max_length=100, index=True)
    location_id = IntegerField()
    player_id = IntegerField()
    gentle_done = BooleanField(default=False)
    excavate_done = BooleanField(default=False)


class Settlement(BaseModel):
    uuid = IntegerField(primary_key=True, index=True)
    location_id = IntegerField()
    player_id = IntegerField()
    name = CharField(max_length=100)
    settlement_type = CharField(max_length=100)
    settlement_type_id = IntegerField()
    population = IntegerField()
    max_population = IntegerField()
    cultural_score = IntegerField()
    daily_gold = IntegerField()
    stock_count = IntegerField()
    max_storage = IntegerField()
    corruption_days = IntegerField()
    corruption_cost = IntegerField()
    last_scanned = DateTimeField(index=True)
    last_visited = DateTimeField(index=True, null=True)
    # The commodity the settlement produces, chosen by the user on the settlements page. The game data does not carry
    # it and its upserts only update the columns they send, so it is never overwritten by them.
    base_commodity_id = IntegerField(null=True)

    @staticmethod
    def set_base_commodity(uuid, player_id, commodity_id):
        """Set the base commodity of the settlement uuid of player_id to commodity_id, a commodity gathered on a land
        type, or clear it when commodity_id is None. Return whether the settlement and the commodity were found."""
        if commodity_id is not None:
            with LandTypeCommodity.database():
                if not LandTypeCommodity.select().where(LandTypeCommodity.commodity_id == commodity_id).exists():
                    return False
        with Settlement.database():
            updated = (
                Settlement.update(base_commodity_id=commodity_id)
                .where((Settlement.uuid == uuid) & (Settlement.player_id == player_id))
                .execute()
            )
        return updated > 0

    @staticmethod
    @gc_paused
    def get_settlements(player_id):
        query = Settlement.select().where(Settlement.player_id == player_id).dicts()

        settlements = {}

        account_uuid = None
        account_name = None
        acc_lat = 0
        acc_lng = 0
        if player_id:
            account_res = Account.get_by_id(player_id)
            if account_res is not None:
                account_uuid = player_id
                account_name = account_res.get("username", "")
                acc_lat = account_res.get("latitude", 0)
                acc_lng = account_res.get("longitude", 0)

        if not account_uuid:
            return settlements

        for b in query:
            location = Location.get_by_id(b["location_id"], account_name)
            b["location"] = location
            b["latitude"] = location["latitude"]
            b["longitude"] = location["longitude"]
            if args.china:
                b["latitude"], b["longitude"] = transform_from_wgs_to_gcj(b["latitude"], b["longitude"])
            b["latitude"] = round(b["latitude"], 5)
            b["longitude"] = round(b["longitude"], 5)

            latitude, longitude = Location._coords_offset(location)
            b["latitude"] = latitude
            b["longitude"] = longitude

            b["sprite"] = Location._result_to_sprite(location)
            b["land_type_name"] = Location._result_to_land_type_name(location)
            b["land_type_id"] = location["land_type_id"]
            b["district_id"] = location["district_id"]

            distance = distance_m(acc_lat, acc_lng, b["latitude"], b["longitude"])
            b["distance"] = distance

            b["almost_full"] = (
                round(100 * (b["stock_count"] / b["max_storage"])) > 90 if b["max_storage"] > 0 else False
            )
            b["is_full"] = b["stock_count"] == b["max_storage"]
            if b["is_full"]:
                b["almost_full"] = False
            b["almost_populated"] = (
                round(100 * (b["population"] / b["max_population"])) > 90 if b["max_population"] > 0 else False
            )
            b["populated"] = b["population"] == b["max_population"]
            if b["populated"]:
                b["almost_populated"] = False

            settlements[b["uuid"]] = b

        return settlements


class ScannedLocation(LatLongModel):
    cellid = UBigIntegerField(primary_key=True)
    latitude = DoubleField()
    longitude = DoubleField()
    last_modified = DateTimeField(index=True, default=datetime.datetime.utcnow, null=True)
    done = BooleanField(default=False)

    band1 = SmallIntegerField(default=-1)
    band2 = SmallIntegerField(default=-1)
    band3 = SmallIntegerField(default=-1)
    band4 = SmallIntegerField(default=-1)
    band5 = SmallIntegerField(default=-1)

    midpoint = SmallIntegerField(default=0)

    width = SmallIntegerField(default=0)

    icon_size = SmallIntegerField(default=150)
    scout_size = SmallIntegerField(default=3)

    fortradius = UBigIntegerField(default=450)
    monradius = UBigIntegerField(default=70)
    scanningforts = SmallIntegerField(default=0)

    class Meta:
        indexes = ((("latitude", "longitude"), False),)
        constraints = [
            Check("band1 >= -1"),
            Check("band1 < 3600"),
            Check("band2 >= -1"),
            Check("band2 < 3600"),
            Check("band3 >= -1"),
            Check("band3 < 3600"),
            Check("band4 >= -1"),
            Check("band4 < 3600"),
            Check("band5 >= -1"),
            Check("band5 < 3600"),
            Check("midpoint >= -130"),
            Check("midpoint <= 130"),
            Check("width >= 0"),
            Check("width <= 130"),
        ]

    @staticmethod
    def get_recent(
        sw_lat, sw_lng, ne_lat, ne_lng, timestamp=0, o_sw_lat=None, o_sw_lng=None, o_ne_lat=None, o_ne_lng=None
    ):
        active_time = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(minutes=15)
        if timestamp > 0:
            query = (
                ScannedLocation.select()
                .where(
                    (ScannedLocation.last_modified >= datetime.datetime.fromtimestamp(timestamp / 1000, datetime.UTC).replace(tzinfo=None))
                    & (ScannedLocation.latitude >= sw_lat)
                    & (ScannedLocation.longitude >= sw_lng)
                    & (ScannedLocation.latitude <= ne_lat)
                    & (ScannedLocation.longitude <= ne_lng)
                )
                .dicts()
            )
        elif o_sw_lat and o_sw_lng and o_ne_lat and o_ne_lng:
            query = (
                ScannedLocation.select()
                .where(
                    (
                        (ScannedLocation.last_modified >= active_time)
                        & (ScannedLocation.latitude >= sw_lat)
                        & (ScannedLocation.longitude >= sw_lng)
                        & (ScannedLocation.latitude <= ne_lat)
                        & (ScannedLocation.longitude <= ne_lng)
                    )
                    & ~(
                        (ScannedLocation.last_modified >= active_time)
                        & (ScannedLocation.latitude >= o_sw_lat)
                        & (ScannedLocation.longitude >= o_sw_lng)
                        & (ScannedLocation.latitude <= o_ne_lat)
                        & (ScannedLocation.longitude <= o_ne_lng)
                    )
                )
                .dicts()
            )
        else:
            query = (
                ScannedLocation.select()
                .where(
                    (ScannedLocation.last_modified >= active_time)
                    & (ScannedLocation.latitude >= sw_lat)
                    & (ScannedLocation.longitude >= sw_lng)
                    & (ScannedLocation.latitude <= ne_lat)
                    & (ScannedLocation.longitude <= ne_lng)
                )
                .order_by(ScannedLocation.last_modified.asc())
                .dicts()
            )

        for result in query:
            if args.china:
                result["latitude"], result["longitude"] = transform_from_wgs_to_gcj(
                    result["latitude"], result["longitude"]
                )
            result["latitude"] = round(result["latitude"], 5)
            result["longitude"] = round(result["longitude"], 5)

            new_lat = result["latitude"]
            new_lng = result["longitude"]
            new_lat = math.floor(new_lat * pow(10, LOCATION_OFFSET - 1)) * pow(10, -1 * (LOCATION_OFFSET - 1))
            new_lng = math.floor(new_lng * pow(10, LOCATION_OFFSET - 1)) * pow(10, -1 * (LOCATION_OFFSET - 1))
            sw_lat = new_lat - (result["scout_size"] - 1) * pow(10, -1 * (LOCATION_OFFSET - 1))
            sw_lng = new_lng - (result["scout_size"] - 1) * pow(10, -1 * (LOCATION_OFFSET - 1))
            ne_lat = new_lat + (result["scout_size"]) * pow(10, -1 * (LOCATION_OFFSET - 1))
            ne_lng = new_lng + (result["scout_size"]) * pow(10, -1 * (LOCATION_OFFSET - 1))

            result["sw_lat"] = sw_lat
            result["sw_lng"] = sw_lng
            result["ne_lat"] = ne_lat
            result["ne_lng"] = ne_lng
        return list(query)

    @staticmethod
    def new_loc(loc):
        return {
            "cellid": cellid(loc),
            "latitude": loc[0],
            "longitude": loc[1],
            "done": False,
            "band1": -1,
            "band2": -1,
            "band3": -1,
            "band4": -1,
            "band5": -1,
            "width": 0,
            "midpoint": 0,
            "icon_size": 150,
            "fortradius": 450,
            "monradius": 70,
            "scanningforts": 0,
            "last_modified": None,
        }

    @staticmethod
    def db_format(scan, band, nowms):
        scan.update({"band" + str(band): nowms})
        scan["done"] = reduce(lambda x, y: x and (scan["band" + str(y)] > -1), list(range(1, 6)), True)
        return scan

    @staticmethod
    def _q_init(scan, start, end, kind, sp_id=None):
        return {
            "loc": scan["loc"],
            "kind": kind,
            "start": start,
            "end": end,
            "step": scan["step"],
            "sp": sp_id,
        }

    @staticmethod
    def get_by_cellids(cellids):
        d = {}
        with ScannedLocation.database():
            query = ScannedLocation.select().where(ScannedLocation.cellid << cellids).dicts()

            for sl in list(query):
                key = "{}".format(sl["cellid"])
                d[key] = sl
        return d

    @staticmethod
    def find_in_locs(loc, locs):
        key = "{}".format(cellid(loc))
        return locs[key] if key in locs else ScannedLocation.new_loc(loc)

    @staticmethod
    def get_by_loc(loc):
        with ScannedLocation.database():
            query = ScannedLocation.select().where(ScannedLocation.cellid == cellid(loc)).dicts()
            result = query[0] if len(list(query)) else ScannedLocation.new_loc(loc)
        return result

    @staticmethod
    def get_times(scan, now_date, scanned_locations):
        s = ScannedLocation.find_in_locs(scan["loc"], scanned_locations)
        if s["done"]:
            return []

        max_val = 3600 * 2 + 250  # Greater than maximum possible value.
        min_val = {"end": max_val}

        nowms = date_secs(now_date)
        if s["band1"] == -1:
            return [ScannedLocation._q_init(scan, nowms, nowms + 3599, "band")]

        # Find next window.
        basems = s["band1"]
        for i in range(2, 6):
            ms = s["band" + str(i)]

            # Skip bands already done.
            if ms > -1:
                continue

            radius = 120 - s["width"] / 2
            end = (basems + s["midpoint"] + radius + (i - 1) * 720 - 10) % 3600
            end = end if end >= nowms else end + 3600

            if end < min_val["end"]:
                min_val = ScannedLocation._q_init(scan, end - radius * 2 + 10, end, "band")

        return [min_val] if min_val["end"] < max_val else []

    @staticmethod
    def update_band(scan, now_date):
        scan["last_modified"] = now_date

        if scan["done"]:
            return scan

        now_secs = date_secs(now_date)
        if scan["band1"] == -1:
            return ScannedLocation.db_format(scan, 1, now_secs)

        basems = scan["band1"]
        delta = (now_secs - basems - scan["midpoint"]) % 3600
        band = int(round(delta / 12 / 60.0) % 5) + 1

        if scan["band" + str(band)] > -1:
            return scan

        offset = (delta + 1080) % 720 - 360
        if abs(offset) > 120 - scan["width"] / 2:
            return scan

        scan = ScannedLocation.db_format(scan, band, now_secs)
        bts = [scan["band" + str(i)] for i in range(1, 6)]
        bts = [ms for ms in bts if ms > -1]
        bts_delta = list([(ms - basems) % 3600 for ms in bts])
        bts_offsets = list([(ms + 1080) % 720 - 360 for ms in bts_delta])
        min_scan = min(bts_offsets)
        max_scan = max(bts_offsets)
        scan["width"] = max_scan - min_scan
        scan["midpoint"] = (max_scan + min_scan) / 2

        return scan

    @staticmethod
    def reset_bands(scan_loc):
        scan_loc["done"] = False
        scan_loc["last_modified"] = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        for i in range(1, 6):
            scan_loc["band" + str(i)] = -1

    @staticmethod
    def select_in_hex(locs):
        cells = []
        for i, e in enumerate(locs):
            cells.append(cellid(e[1]))

        in_hex = []
        return in_hex


class CommodityType(BaseModel):
    uuid = IntegerField(primary_key=True, index=True)
    name = CharField(max_length=250, null=True)
    parent_id = IntegerField(default=0)
    level = IntegerField(default=0)
    image = CharField(max_length=250, null=True)
    buying_price = IntegerField(default=0)
    premium_price = IntegerField(default=0)

    @staticmethod
    def get_all_commodity_types_as_dict():
        with CommodityType.database():
            query = CommodityType.select().dicts()
            return {b["uuid"]: b for b in query}


class Commodity(BaseModel):
    uuid = IntegerField(primary_key=True, index=True)
    name = CharField(max_length=250, null=True)
    image = CharField(max_length=250, null=True)
    commodity_type_id = IntegerField(default=0)
    tribal = BooleanField(default=False)
    selling_price = IntegerField(default=0)
    buying_price = IntegerField(default=0)
    description = CharField(max_length=250, null=True)

    @staticmethod
    def get_all_commodities_as_dict():
        with Commodity.database():
            query = Commodity.select().dicts()
            return {b["uuid"]: b for b in query}


class LandTypeCommodity(BaseModel):
    """A commodity that can be gathered on a land type, from the land_type_commodities of the static data."""

    uuid = CharField(primary_key=True, max_length=50)
    land_type_id = IntegerField(index=True)
    commodity_id = IntegerField(index=True)
    yield_percentage = DoubleField(default=0)

    @staticmethod
    def make_uuid(land_type_id, commodity_id):
        return f"{land_type_id}_{commodity_id}"

    @staticmethod
    def get_land_type_ids(commodity_ids):
        """Return the ids of the land types on which any of commodity_ids can be gathered."""
        if not commodity_ids:
            return set()
        with LandTypeCommodity.database():
            query = LandTypeCommodity.select(LandTypeCommodity.land_type_id).where(
                LandTypeCommodity.commodity_id.in_(list(commodity_ids))
            )
            return {row.land_type_id for row in query}

    @staticmethod
    def get_gatherable_commodities():
        """Return the commodities that can be gathered on a land type, with their type name and land type ids."""
        with LandTypeCommodity.database():
            land_type_ids = {}
            for row in LandTypeCommodity.select().dicts():
                land_type_ids.setdefault(row["commodity_id"], []).append(row["land_type_id"])

        commodity_types = CommodityType.get_all_commodity_types_as_dict()
        commodities = []
        for uuid, commodity in Commodity.get_all_commodities_as_dict().items():
            if uuid not in land_type_ids:
                continue
            commodity_type = commodity_types.get(commodity["commodity_type_id"], {})
            commodities.append(
                {
                    "id": uuid,
                    "name": commodity["name"],
                    "image": commodity["image"],
                    "type_id": commodity["commodity_type_id"],
                    "type_name": commodity_type.get("name", ""),
                    "land_type_ids": sorted(land_type_ids[uuid]),
                }
            )
        return sorted(commodities, key=lambda c: (c["type_name"] or "", c["name"] or ""))


# The areas with a ranking in the public API, in the order their rankings are fetched.
RANKING_AREA_TYPES = ("world", "continent", "country", "region")


class RankingArea(BaseModel):
    """An area with a ranking in the public API: the world, a continent, a country or a region.

    The uuid is <area_type>_<id>, as the ids of the continents, countries and regions overlap; the world is world_0.
    The ranking of a tracked area is fetched once a day (see next_to_fetch); ranking_updated is when it was fetched.
    The world is always tracked: only the continents, countries and regions can be untracked.
    """

    uuid = CharField(primary_key=True, max_length=32)
    area_type = CharField(max_length=10, index=True)
    area_id = IntegerField()
    name = Utf8mb4CharField(max_length=250, default="")
    code = CharField(max_length=10, null=True)
    continent_id = IntegerField(null=True)
    country_id = IntegerField(null=True)
    track = BooleanField(default=False, index=True)
    ranking_updated = DateTimeField(null=True)
    last_scanned = DateTimeField()

    WORLD_UUID = "world_0"

    @staticmethod
    def make_uuid(area_type, area_id):
        return f"{area_type}_{area_id}"

    @staticmethod
    def world_row(now):
        return {
            "uuid": RankingArea.WORLD_UUID,
            "area_type": "world",
            "area_id": 0,
            "name": "World",
            "code": None,
            "continent_id": None,
            "country_id": None,
            "track": True,
            "last_scanned": now,
        }

    @staticmethod
    def ensure_world():
        """Create the world when it is missing, tracked, so its ranking is fetched before the areas are, and keep it
        tracked."""
        with RankingArea.database():
            world = RankingArea.select(RankingArea.track).where(RankingArea.uuid == RankingArea.WORLD_UUID).first()
            if world is None:
                now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
                RankingArea.insert(RankingArea.world_row(now)).execute()
            elif not world.track:
                RankingArea.update(track=True).where(RankingArea.uuid == RankingArea.WORLD_UUID).execute()

    @staticmethod
    def get_areas(tracked_only=False):
        """Return the areas, the world first, then the continents, countries and regions, each by name."""
        RankingArea.ensure_world()
        with RankingArea.database():
            query = RankingArea.select()
            if tracked_only:
                query = query.where(RankingArea.track == True)  # noqa: E712
            areas = list(query.dicts())
        areas.sort(key=lambda area: (RANKING_AREA_TYPES.index(area["area_type"]), area["name"].lower()))
        return areas

    @staticmethod
    def store_areas(rows):
        """Insert the new areas of rows and update the name, code and parents of the known ones, keeping their track
        and ranking_updated. Return the number of new areas."""
        with RankingArea.database():
            known = {row.uuid for row in RankingArea.select(RankingArea.uuid)}
            new_rows = [row for row in rows if row["uuid"] not in known]
            with RankingArea.database().atomic():
                for row in rows:
                    if row["uuid"] in known:
                        changes = {key: value for key, value in row.items() if key not in ("uuid", "area_type", "area_id")}
                        RankingArea.update(changes).where(RankingArea.uuid == row["uuid"]).execute()
                for start in range(0, len(new_rows), 100):
                    RankingArea.insert_many(new_rows[start : start + 100]).execute()
        return len(new_rows)

    @staticmethod
    def set_track(uuid, track):
        """Track the ranking of the area uuid, or stop tracking it. Return False when there is no such area, or when
        it is the world, which is always tracked."""
        if uuid == RankingArea.WORLD_UUID:
            return bool(track)
        with RankingArea.database():
            return RankingArea.update(track=bool(track)).where(RankingArea.uuid == uuid).execute() > 0

    @staticmethod
    def set_ranking_updated(uuid, when):
        with RankingArea.database():
            RankingArea.update(ranking_updated=when).where(RankingArea.uuid == uuid).execute()

    @staticmethod
    def next_to_fetch(now):
        """Return the next tracked area whose ranking needs fetching, or None, as merchantbot picks them.

        First the areas never fetched or fetched more than 24 hours ago, the world first, then the continents,
        countries and regions, the oldest first. When there are none, from 02:00 UTC on, the areas fetched on the
        previous UTC day, in the same order: so every tracked ranking is fetched again each day.
        """
        RankingArea.ensure_world()
        stale_before = now - datetime.timedelta(hours=24)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_start = today_start - datetime.timedelta(days=1)
        conditions = [
            RankingArea.ranking_updated.is_null() | (RankingArea.ranking_updated < stale_before),
        ]
        if now >= today_start + datetime.timedelta(hours=2):
            conditions.append(
                (RankingArea.ranking_updated >= yesterday_start) & (RankingArea.ranking_updated < today_start)
            )
        with RankingArea.database():
            for condition in conditions:
                for area_type in RANKING_AREA_TYPES:
                    query = (
                        RankingArea.select()
                        .where((RankingArea.track == True) & (RankingArea.area_type == area_type) & condition)  # noqa: E712
                        .order_by(RankingArea.ranking_updated.asc(), RankingArea.uuid)
                        .limit(1)
                        .dicts()
                    )
                    for area in query:
                        return area
        return None


class RankingEntry(BaseModel):
    """A position in the ranking of an area, as the public API last returned it. The uuid is <area uuid>_<rank>."""

    uuid = CharField(primary_key=True, max_length=48)
    area_uuid = CharField(max_length=32, index=True)
    rank = IntegerField()
    player_id = IntegerField(null=True, index=True)
    name = Utf8mb4CharField(max_length=250, default="")
    title = Utf8mb4CharField(max_length=250, default="")
    might = IntegerField(default=0)
    last_scanned = DateTimeField()

    @staticmethod
    def replace_ranking(area_uuid, entries, now):
        """Replace the ranking of the area area_uuid by entries of the public API (rank, player_id, name, title,
        might). Return the number of positions stored."""
        rows = {}
        for entry in entries:
            rank = entry.get("rank")
            if not rank or not entry.get("name"):
                continue
            rows[rank] = {
                "uuid": f"{area_uuid}_{rank}",
                "area_uuid": area_uuid,
                "rank": rank,
                "player_id": entry.get("player_id"),
                "name": entry.get("name") or "",
                "title": entry.get("title") or "",
                "might": entry.get("might") or 0,
                "last_scanned": now,
            }
        rows = list(rows.values())
        with RankingEntry.database():
            with RankingEntry.database().atomic():
                RankingEntry.delete().where(RankingEntry.area_uuid == area_uuid).execute()
                for start in range(0, len(rows), 100):
                    RankingEntry.insert_many(rows[start : start + 100]).execute()
        return len(rows)

    @staticmethod
    def get_leaderboard():
        """Return the tracked areas and every account with its positions in their rankings.

        A position is matched to an account by its player id, or by the name when the ranking has no player id.
        The positions of a player are {area uuid: {"rank": rank, "might": might}}.
        """
        areas = RankingArea.get_areas(tracked_only=True)
        area_uuids = [area["uuid"] for area in areas]
        with Account.database():
            players = list(Account.select(Account.uuid, Account.username, Account.call_title).dicts())
            entries = []
            if area_uuids:
                entries = list(
                    RankingEntry.select(
                        RankingEntry.area_uuid, RankingEntry.rank, RankingEntry.player_id, RankingEntry.name,
                        RankingEntry.might,
                    )
                    .where(RankingEntry.area_uuid << area_uuids)
                    .dicts()
                )
        by_id = {player["uuid"]: player for player in players}
        by_name = {player["username"]: player for player in players if player["username"]}
        for player in players:
            player["positions"] = {}
        for entry in entries:
            player = by_id.get(entry["player_id"]) if entry["player_id"] else by_name.get(entry["name"])
            if player is not None:
                player["positions"][entry["area_uuid"]] = {"rank": entry["rank"], "might": entry["might"]}
        return {"areas": areas, "players": players}


class Versions(BaseModel):
    key = Utf8mb4CharField()
    val = SmallIntegerField()

    class Meta:
        primary_key = False


def db_updater(q, db):
    while True:
        try:
            while True:
                model, data = q.get()

                start_timer = default_timer()
                bulk_upsert(model, data, db)
                q.task_done()

                log.debug(
                    "Upserted to %s, %d records (upsert queue remaining: %d) in %.6f seconds.",
                    model.__name__,
                    len(data),
                    q.qsize(),
                    default_timer() - start_timer,
                )

                # Helping out the GC.
                del model
                del data

                if q.qsize() > 50:
                    log.warning("DB queue is > 50 (@%d); try increasing --db-threads.", q.qsize())
        except Exception as e:
            log.exception("Exception in db_updater: %s", repr(e))
            time.sleep(5)


def clean_db_loop(args):
    regular_cleanup_secs = 60
    full_cleanup_timer = default_timer()
    full_cleanup_secs = 600
    while True:
        try:
            db_cleanup_regular()

            now = default_timer()
            if now - full_cleanup_timer > full_cleanup_secs:
                if args.db_cleanup_account > 0:
                    db_clean_accounts(args.db_cleanup_account)

                log.info("Full database cleanup completed.")
                full_cleanup_timer = now

            time.sleep(regular_cleanup_secs)
        except Exception as e:
            log.exception("Database cleanup failed: %s.", e)


def db_clean_accounts(age_hours):
    log.debug("Beginning cleanup of old account data.")
    start_timer = default_timer()

    account_info_timeout = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(hours=age_hours)

    with Account.database().execution_context():
        query = Account.delete().where(Account.last_scanned < account_info_timeout)
        rows = query.execute()
        log.debug("Deleted %d old Account entries.", rows)

    time_diff = default_timer() - start_timer
    log.debug("Completed cleanup of old Account data in %.6f seconds.", time_diff)


def db_cleanup_regular():
    log.debug("Regular database cleanup started.")
    start_timer = default_timer()

    time_diff = default_timer() - start_timer
    log.debug("Completed regular cleanup in %.6f seconds.", time_diff)


def bulk_upsert(model, data, db):
    rows = data.values()

    if db.is_closed():
        db.connect()
        log.debug("Database connection is closed, connect again")

    with db.atomic():
        for row in rows:
            log.debug("Inserting items info: {}".format(model.__name__))
            model.insert(row).on_conflict(update=row).execute()
    return True


def create_tables(db):
    tables = [
        Account,
        Location,
        LocationAction,
        Settlement,
        ScannedLocation,
        CommodityType,
        Commodity,
        LandTypeCommodity,
        RankingArea,
        RankingEntry,
    ]
    with db:
        for table in tables:
            if not table.table_exists():
                log.info("Creating table: %s", table.__name__)
                db.create_tables([table], safe=True)
            else:
                log.debug("Skipping table %s, it already exists.", table.__name__)


def drop_tables(db):
    tables = [
        Account,
        Location,
        LocationAction,
        Settlement,
        ScannedLocation,
        CommodityType,
        Commodity,
        LandTypeCommodity,
        RankingArea,
        RankingEntry,
        Versions,
    ]
    with db:
        db.execute_sql("SET FOREIGN_KEY_CHECKS=0;")
        for table in tables:
            if table.table_exists():
                log.info("Dropping table: %s", table.__name__)
                db.drop_tables([table], safe=True)

        db.execute_sql("SET FOREIGN_KEY_CHECKS=1;")


def verify_table_encoding(db):
    with db:
        cmd_sql = (
            """
            SELECT table_name FROM information_schema.tables WHERE
            table_collation != 'utf8mb4_unicode_ci'
            AND table_schema = '%s';
            """
            % args.db_name
        )
        change_tables = db.execute_sql(cmd_sql)

        cmd_sql = "SHOW tables;"
        tables = db.execute_sql(cmd_sql)

        if change_tables.rowcount > 0:
            log.info("Changing collation and charset on %s tables.", change_tables.rowcount)

            if change_tables.rowcount == tables.rowcount:
                log.info("Changing whole database, this might a take while.")

            db.execute_sql("SET FOREIGN_KEY_CHECKS=0;")
            for table in change_tables:
                log.debug("Changing collation and charset on table %s.", table[0])
                cmd_sql = """ALTER TABLE %s CONVERT TO CHARACTER SET utf8mb4
                            COLLATE utf8mb4_unicode_ci;""" % str(
                    table[0]
                )
                db.execute_sql(cmd_sql)
            db.execute_sql("SET FOREIGN_KEY_CHECKS=1;")


def verify_database_schema(db):
    if not Versions.table_exists():
        db.create_tables([Versions])

        if ScannedLocation.table_exists():
            # Versions table doesn't exist, but there are tables. This must
            # mean the user is coming from a database that existed before we
            # started tracking the schema version. Perform a full upgrade.
            Versions.insert({Versions.key: "schema_version", Versions.val: 0}).execute()
            database_migrate(db, 0)
        else:
            Versions.insert({Versions.key: "schema_version", Versions.val: db_schema_version}).execute()

    else:
        db_ver = Versions.get(Versions.key == "schema_version").val

        if db_ver < db_schema_version:
            if not database_migrate(db, db_ver):
                log.error("Error migrating database")
                sys.exit(1)

        elif db_ver > db_schema_version:
            log.error(
                "Your database version (%i) appears to be newer than the code supports (%i).", db_ver, db_schema_version
            )
            log.error("Please upgrade your code base or drop all tables in your database.")
            sys.exit(1)
    db.close()


def database_migrate(db, old_ver):
    # Update database schema version.
    Versions.update(val=db_schema_version).where(Versions.key == "schema_version").execute()

    log.info("Detected database version %i, updating to %i...", old_ver, db_schema_version)

    # Perform migrations here.
    migrator = MySQLMigrator(db)

    if old_ver < 1:
        create_tables(db)

    if old_ver < 2:
        create_tables(db)

    if old_ver < 3:
        migrate(
            migrator.add_column("settlement", "last_visited", DateTimeField(index=True, null=True)),
        )

    if old_ver < 4:
        migrate(
            migrator.add_column("scannedlocation", "scout_size", SmallIntegerField(default=3)),
        )

    if old_ver < 5:
        create_tables(db)

    if old_ver < 6:
        # The map selects the locations of its bounds: index them by coordinates, unless an index already does.
        location_indexes = db.get_indexes("location")
        if not any(index.columns[:2] == ["latitude", "longitude"] for index in location_indexes):
            migrate(
                migrator.add_index("location", ("latitude", "longitude"), False),
            )

    if old_ver < 7:
        # The areas of the public API with their rankings.
        create_tables(db)

    if old_ver < 8:
        # The commodity a settlement produces, chosen by the user.
        if "base_commodity_id" not in [column.name for column in db.get_columns("settlement")]:
            migrate(migrator.add_column("settlement", "base_commodity_id", IntegerField(null=True)))

    log.info("Schema upgrade complete.")
    return True
