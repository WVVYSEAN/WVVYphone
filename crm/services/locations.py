"""
Deciding whether a lead's location is in California.

The Apify actor filters on *company* state, not person state, so a search
restricted to California companies still returns people who list themselves in
Dallas or New York. Contact.location holds the person's LinkedIn location, and
LinkedIn writes it inconsistently: "Los Angeles, California, United States",
"Los Angeles, United States", "Greater Los Angeles Area", or nothing at all.

Only about half of these name the state, so matching on "California" alone
misses a large, obviously-Californian chunk. The rest is resolved with a list
of place names taken from the data itself.

The rule errs towards excluding: a location we can't place is not California.
Somewhere ambiguous (Pasadena, Roseville, Ontario) counts as California only
because every company in these imports is Californian, which makes the
California reading of the name overwhelmingly the likely one.
"""
import re
import shlex

# Any of these means the lead is not in the US, and settles it before a city
# name can be misread — "Ontario, Canada" is not Ontario, California.
_NON_US = shlex.split(
    'canada alberta ontario quebec manitoba saskatchewan '
    '"united kingdom" england scotland wales ireland '
    'philippines visayas luzon mindanao manila davao calabarzon '
    'india karnataka telangana maharashtra "uttar pradesh" bengaluru hyderabad '
    'mexico argentina brazil chile colombia peru ecuador venezuela uruguay '
    '"costa rica" guatemala panama "dominican republic" '
    '"united arab emirates" dubai israel turkey egypt nigeria kenya '
    'australia "new zealand" singapore "hong kong" china japan korea taiwan '
    'thailand vietnam indonesia malaysia pakistan bangladesh '
    'germany france spain portugal italy netherlands belgium switzerland '
    'austria poland czechia romania hungary ukraine greece '
    'sweden norway denmark finland'
)

# Every US state but California. A location naming one of these is not ours.
_OTHER_STATES = shlex.split(
    'alabama alaska arizona arkansas colorado connecticut delaware florida '
    'georgia hawaii idaho illinois indiana iowa kansas kentucky louisiana '
    'maine maryland massachusetts michigan minnesota mississippi missouri '
    'montana nebraska nevada "new hampshire" "new jersey" "new mexico" '
    '"new york" "north carolina" "south carolina" "north dakota" "south dakota" '
    'ohio oklahoma oregon pennsylvania "rhode island" tennessee texas utah '
    'vermont virginia washington "west virginia" wisconsin wyoming '
    '"district of columbia"'
)

# California places that appear in the imported data without the state name.
_CA_PLACES = shlex.split(
    '"los angeles" "san francisco" "san diego" "san jose" sacramento oakland fresno '
    'orange "orange county" "bay area" "silicon valley" "long beach" irvine '
    '"beverly hills" "santa monica" "santa barbara" "santa ana" "santa clara" '
    '"santa cruz" "santa rosa" "newport beach" "huntington beach" '
    '"manhattan beach" "redondo beach" "hermosa beach" "laguna beach" '
    '"seal beach" "costa mesa" anaheim carlsbad encinitas tustin "san mateo" '
    '"palo alto" pasadena modesto bakersfield berkeley "walnut creek" '
    'roseville rocklin corona ontario riverside temecula murrieta menifee '
    'hemet ventura oxnard "thousand oaks" "simi valley" camarillo glendale '
    'burbank torrance "culver city" "marina del rey" malibu calabasas '
    '"west hollywood" "el segundo" "palos verdes" "dana point" "san clemente" '
    '"mission viejo" "laguna niguel" "aliso viejo" "lake forest" '
    '"rancho santa margarita" "san juan capistrano" "ladera ranch" '
    '"trabuco canyon" "corona del mar" "fountain valley" "garden grove" '
    '"buena park" fullerton brea whittier covina "west covina" claremont '
    '"chino hills" "rancho cucamonga" "moreno valley" "san bernardino" '
    'victorville "san dimas" arcadia cerritos gardena cypress westminster '
    '"los alamitos" "chula vista" escondido oceanside vista poway "la mesa" '
    '"el cajon" "san marcos" "solana beach" "del mar" "la jolla" fallbrook '
    '"san luis obispo" "paso robles" salinas monterey watsonville aptos '
    'capitola "los gatos" campbell cupertino sunnyvale "mountain view" '
    '"menlo park" "redwood city" "south san francisco" "san rafael" novato '
    'petaluma sausalito "mill valley" napa sonoma vacaville fairfield '
    'pleasanton livermore dublin fremont hayward "san leandro" alameda '
    'concord danville "san ramon" antioch "castro valley" milpitas tracy '
    'stockton "elk grove" folsom "el dorado hills" "rancho cordova" '
    '"fair oaks" carmichael "west sacramento" davis chico redding truckee '
    '"lake arrowhead" "palm springs" "palm desert" clovis visalia '
    '"santa clarita" "westlake village" "san gabriel" ojai healdsburg'
)


def _phrases(words):
    return re.compile(r'\b(' + '|'.join(w.replace(' ', r'\s+') for w in words) + r')\b')


_NON_US_RE = _phrases(_NON_US)
_OTHER_STATE_RE = _phrases(_OTHER_STATES)
_CA_PLACE_RE = _phrases(_CA_PLACES)


def is_california(location):
    """Whether a LinkedIn-style location string reads as California."""
    text = (location or '').strip().lower()
    if not text:
        return False
    # Named first, before anywhere else can claim it: "Ontario, California" is
    # ours, "Ontario, Canada" is not.
    if 'california' in text:
        return True
    if _NON_US_RE.search(text):
        return False
    if _OTHER_STATE_RE.search(text):
        return False
    return bool(_CA_PLACE_RE.search(text))
