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
import geopy

from merchant.utils import get_args, cellid, date_secs
from merchant.transform import transform_from_wgs_to_gcj, get_new_coords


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


db_schema_version = 6

LOCATION_OFFSET = 4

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

            dd_lat = b["latitude"]
            dd_lng = b["longitude"]
            distance = round(geopy.distance.geodesic((acc_lat, acc_lng), (dd_lat, dd_lng)).km * 1000)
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

            dd_lat = b["latitude"]
            dd_lng = b["longitude"]
            distance = round(geopy.distance.geodesic((acc_lat, acc_lng), (dd_lat, dd_lng)).km * 1000)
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
            b["district_id"] = location["district_id"]

            dd_lat = b["latitude"]
            dd_lng = b["longitude"]
            distance = round(geopy.distance.geodesic((acc_lat, acc_lng), (dd_lat, dd_lng)).km * 1000)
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


class Versions(BaseModel):
    key = Utf8mb4CharField()
    val = SmallIntegerField()

    class Meta:
        primary_key = False


def hex_bounds(center, steps=None, radius=None):
    sp_dist = 0.07 * (2 * steps + 1) if steps else radius
    n = get_new_coords(center, sp_dist, 0)[0]
    e = get_new_coords(center, sp_dist, 90)[1]
    s = get_new_coords(center, sp_dist, 180)[0]
    w = get_new_coords(center, sp_dist, 270)[1]
    return n, e, s, w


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

    log.info("Schema upgrade complete.")
    return True
