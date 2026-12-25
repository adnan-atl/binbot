from pydantic import BaseModel, Field


class AddressOut(BaseModel):
    uprn: str | None
    line: str
    house_number: str | None


class PostcodeOut(BaseModel):
    postcode: str
    council: str
    gss_code: str
    supported: bool
    needs_house_number: bool
    needs_uprn: bool
    round_known: bool = False  # a neighbour on this postcode already has a calendar
    neighbours: int = 0  # households in this postcode district using it (0 when under 3)
    addresses: list[AddressOut] = Field(default_factory=list)


class StartIn(BaseModel):
    postcode: str
    uprn: str | None = None
    house_number: str | None = None
    address_line: str | None = None
    referral_code: str | None = None


class BinOut(BaseModel):
    setting_id: str | None = None
    bin_type_id: str | None = None
    label: str
    category: str
    colour: str | None = None
    # No colour known but the council only uses these (e.g. black or grey): ask between them
    colour_options: list[str] = Field(default_factory=list)
    # One "Recycling" collection that goes out in several containers (red, green, blue boxes)
    colours: list[str] = Field(default_factory=list)
    purpose: str = ""  # what goes in it, when the label alone doesn't say
    days: list[str]
    frequency: str
    frequency_source: str = ""  # calendar | policy | unknown | "" (resident's own rule)
    next: str | None
    # The next few actual collection dates (ISO), so rotating bins can show which week is which
    upcoming: list[str] = Field(default_factory=list)
    enabled: bool = True
    manual: bool = False
    anchor: str | None = None  # the resident's own rule: which week a rotating bin is on
    moves: dict[str, str | None] = Field(default_factory=dict)  # their holiday changes
    # Collected (nearly) every day: shown, but never reminded about (normalize.is_daily)
    daily: bool = False


class QuickBinOut(BaseModel):
    category: str
    label: str
    frequency: str
    colour: str | None = None
    colour_options: list[str] = Field(default_factory=list)
    moves: dict[str, str | None] = Field(default_factory=dict)  # usual day -> the day it goes instead
    goes_with: str | None = None  # garden waste that goes out the same day as this kind of bin


class QuickOut(BaseModel):
    bins: list[QuickBinOut]
    garden: QuickBinOut | None = None


class StartOut(BaseModel):
    user_id: str
    property_id: str
    council: str
    source: str  # council | neighbours | map | manual | demo
    bins: list[BinOut]
    shared: bool = False  # calendar reused from the postcode round, not fetched for this home
    error: str | None = None
    council_down: bool = False  # the council's website is down: try again later, or add by hand
    # The council blocks automated lookups: its own bin-day page, for the resident to check
    # their days on before typing them in.
    checker_url: str | None = None
    # ...and the bins it collects and how often, so they only give their day and the next dates
    quick: QuickOut | None = None


class OwnCalendarIn(BaseModel):
    uprn: str | None = None
    house_number: str | None = None
    address_line: str | None = None


class BinIn(BaseModel):
    setting_id: str | None = None  # existing setting to update; omit to add
    label: str
    category: str
    enabled: bool = True
    days: list[str] | None = None  # when set: manual rule
    frequency: str | None = None
    anchor: str | None = None
    # Holiday changes to the rule: {"2026-12-25": "2026-12-28", "2027-01-01": null (none)}
    moves: dict[str, str | None] | None = None
    colour: str | None = Field(default=None, max_length=24)  # blue, black, green, brown, grey, purple...


class BinsIn(BaseModel):
    bins: list[BinIn]
    removed: list[str] = Field(default_factory=list)  # setting ids


class PhoneIn(BaseModel):
    phone: str
    consent: bool = True
    marketing_consent: bool = False  # opt-in only; never defaulted on


class PrefsIn(BaseModel):
    mode: str = "night_before"  # the only mode: reminders come the evening before
    time: str  # "19:00"


class ReferralOut(BaseModel):
    code: str
    link: str
    share_text: str
    referrals: int
    level: int
    level_name: str
    next_at: int | None


class ReminderOut(BaseModel):
    collection_date: str
    send_at: str
    bins: list[dict]
    status: str


class InboundIn(BaseModel):
    phone: str
    text: str


class HumanIn(BaseModel):
    token: str = Field(max_length=4096)
