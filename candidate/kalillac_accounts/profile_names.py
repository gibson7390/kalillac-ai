"""Display names: the curated generator and the authoritative validation (Phase 4C.2).

A display name is how Kalillac greets a signed-in customer ("Hey there, FoxTrout!"). It is not public: the
interface shows it only to that signed-in account (it is stored in the account database, so authorized operational
access and database backups include it). It is not an account identifier, a credential or an authorization authority, it is never used to find
an account, and it is not unique: two accounts may have the same name, as two people may.

Generated names
    Two words from curated lists, joined without a space: a descriptive word (Lunar, Arctic, Copper...) and an
    animal (Wolf, Falcon, Otter...), as in FoxTrout, LunarWolf or ArcticFalcon. Chosen with the operating
    system's cryptographic generator (secrets), never from an email address, IP address, device or any other
    fact about the customer. About 25,000 combinations; no numeric suffix (names are not identifiers, so there is
    nothing to make unique). Every word was chosen to be inoffensive alone and in any combination; the tests check
    every combination's word boundary against a list of offensive fragments.

Customer-chosen names (validate_display_name)
    After Unicode NFC normalization, trimming and collapsing runs of spaces:
    * 1 to 32 characters (code points);
    * letters and combining marks of any script, decimal digits, the space, and four joining marks:
      hyphen-minus, apostrophe (straight or typographic), full stop and underscore;
    * zero-width joiner and non-joiner only between two letters or marks (Persian and Indic names need them);
    * at least one letter; the first character a letter or digit, the last not a hyphen, apostrophe or
      underscore; no two joining marks or spaces in a row (except a full stop and a space, "Dr. Rivera");
      at most four combining marks in a row.
    Everything else is refused: control and format characters (bidirectional overrides and isolates among them),
    symbols, emoji, angle brackets, quotes, ampersands and other markup characters. The interface renders a name
    as text, isolated for direction, so even an allowed name can never become markup.
"""
from __future__ import annotations

import secrets
import unicodedata

DISPLAY_NAME_MAX = 32
DISPLAY_NAME_MIN = 1
# Characters looked at before normalization: a longer value is refused at once, without further work.
RAW_MAX = 256
JOINING = frozenset(" -'’._")
ZERO_WIDTH_JOINERS = frozenset("\u200c\u200d")
MAX_COMBINING_RUN = 4

# Error codes (the account error contract: {"error": code}).
REQUIRED = "display_name_required"
LENGTH = "display_name_length"
CHARACTERS = "display_name_characters"

FIRST_WORDS = (
    "Alpine", "Amber", "Arctic", "Aspen", "Astral", "Atlantic", "Autumn", "Azure", "Beacon", "Birch", "Blaze",
    "Bold", "Boreal", "Bramble", "Brave", "Breezy", "Bright", "Bronze", "Brook", "Calm", "Canyon", "Cascade",
    "Cedar", "Cinder", "Cipher", "Citrine", "Clever", "Clover", "Coastal", "Cobalt", "Comet", "Copper", "Coral",
    "Cosmic", "Crystal", "Cypress", "Daring", "Dawn", "Daybreak", "Delta", "Eastern", "Ember", "Emerald", "Evening",
    "Fern", "Flint", "Frost", "Galaxy", "Garnet", "Gentle", "Glacier", "Glade", "Golden", "Granite", "Graphite",
    "Grove", "Harbor", "Harvest", "Hazel", "Heather", "Honey", "Horizon", "Iron", "Jade", "Jolly", "Keen", "Lagoon",
    "Larch", "Lilac", "Lotus", "Loyal", "Lucent", "Lucid", "Lucky", "Lumen", "Lunar", "Maple", "Marble", "Meadow",
    "Meridian", "Merry", "Mesa", "Meteor", "Midnight", "Mighty", "Mint", "Misty", "Moonlit", "Morning", "Moss",
    "Neon", "Nimble", "Nimbus", "Noble", "Northern", "Nova", "Ocean", "Onyx", "Opal", "Orbit", "Orchid", "Pacific",
    "Pearl", "Pebble", "Pepper", "Photon", "Pixel", "Platinum", "Plucky", "Polar", "Prairie", "Prism", "Quantum",
    "Quasar", "Quiet", "Quill", "Radiant", "Rapid", "Reef", "Regal", "Ridge", "River", "Royal", "Ruby", "Russet",
    "Rustic", "Saffron", "Sage", "Sapphire", "Silk", "Silver", "Slate", "Solar", "Southern", "Spark", "Spectrum",
    "Spring", "Starlit", "Steel", "Stellar", "Sterling", "Stormy", "Summer", "Summit", "Sunlit", "Sunny", "Sunrise",
    "Swift", "Tawny", "Teal", "Tempest", "Thistle", "Thunder", "Tidal", "Timber", "Topaz", "Twilight", "Urban",
    "Valley", "Vector", "Velvet", "Violet", "Vivid", "Western", "Willow", "Winter", "Wise", "Zenith", "Zephyr",
)

ANIMALS = (
    "Antelope", "Armadillo", "Avocet", "Badger", "Bear", "Beluga", "Bison", "Bluebird", "Bobcat", "Buffalo",
    "Bunting", "Capybara", "Cardinal", "Caribou", "Chameleon", "Cheetah", "Chinchilla", "Coati", "Condor", "Crane",
    "Cricket", "Dingo", "Dolphin", "Dormouse", "Dove", "Dragonfly", "Eagle", "Egret", "Eland", "Elk", "Ermine",
    "Falcon", "Fawn", "Ferret", "Finch", "Firefly", "Flamingo", "Fox", "Gannet", "Gazelle", "Gecko", "Giraffe",
    "Goldfinch", "Gopher", "Hamster", "Hare", "Hawk", "Hedgehog", "Heron", "Hippo", "Hornet", "Ibex", "Ibis",
    "Impala", "Jaguar", "Jay", "Jerboa", "Kangaroo", "Kestrel", "Kingfisher", "Kite", "Kiwi", "Koala", "Kudu",
    "Ladybug", "Lark", "Lemur", "Leopard", "Lion", "Llama", "Lobster", "Lynx", "Macaw", "Magpie", "Manatee",
    "Mantis", "Marlin", "Marten", "Meerkat", "Mink", "Mongoose", "Moose", "Mustang", "Narwhal", "Newt", "Numbat",
    "Ocelot", "Okapi", "Orca", "Oriole", "Oryx", "Osprey", "Otter", "Owl", "Panda", "Pangolin", "Panther", "Parrot",
    "Partridge", "Pelican", "Penguin", "Pheasant", "Pika", "Plover", "Puffin", "Puma", "Quail", "Quetzal", "Quokka",
    "Rabbit", "Raven", "Reindeer", "Rhino", "Robin", "Salmon", "Sandpiper", "Shark", "Skylark", "Sparrow",
    "Springbok", "Squirrel", "Stag", "Stallion", "Starling", "Stingray", "Stork", "Sturgeon", "Swan", "Tapir",
    "Tern", "Thrush", "Tiger", "Tortoise", "Toucan", "Trout", "Tuna", "Turtle", "Vole", "Wallaby", "Walrus",
    "Warbler", "Whale", "Wildcat", "Wolf", "Wolverine", "Wombat", "Wren", "Yak", "Zebra", "Zebu",
)


def generate_display_name(avoid: str | None = None) -> str:
    """A fresh curated name, never `avoid` (the customer's current name, when asking for another)."""
    while True:
        name = secrets.choice(FIRST_WORDS) + secrets.choice(ANIMALS)
        if name != avoid:
            return name


def _letter_or_mark(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LM"


def validate_display_name(value: object) -> tuple[str | None, str | None]:
    """(the normalized name, None) or (None, an error code). The server's rule; the interface only mirrors it."""
    if type(value) is not str:
        return None, CHARACTERS
    if len(value) > RAW_MAX:
        return None, LENGTH
    name = unicodedata.normalize("NFC", value).strip()
    if not name:
        return None, REQUIRED
    name = " ".join(part for part in name.split(" ") if part)
    if not DISPLAY_NAME_MIN <= len(name) <= DISPLAY_NAME_MAX:
        return None, LENGTH
    combining = 0
    for index, ch in enumerate(name):
        category = unicodedata.category(ch)
        combining = combining + 1 if category[0] == "M" else 0
        if combining > MAX_COMBINING_RUN:
            return None, CHARACTERS
        if category[0] in "LM" or category == "Nd":
            continue
        if ch in JOINING:
            # One joining mark or space at a time, except a full stop before a space ("Dr. Rivera").
            if index == 0 or (name[index - 1] in JOINING and not (name[index - 1] == "." and ch == " ")):
                return None, CHARACTERS
            continue
        if (ch in ZERO_WIDTH_JOINERS and 0 < index < len(name) - 1
                and _letter_or_mark(name[index - 1]) and _letter_or_mark(name[index + 1])):
            continue
        return None, CHARACTERS
    first = unicodedata.category(name[0])
    if not (first[0] == "L" or first == "Nd") or not any(unicodedata.category(ch)[0] == "L" for ch in name):
        return None, CHARACTERS
    if name[-1] in JOINING and name[-1] != ".":
        return None, CHARACTERS
    return name, None
