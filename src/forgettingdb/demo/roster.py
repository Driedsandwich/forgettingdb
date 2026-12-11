"""Generate example rows and their fixed activity patterns."""

from dataclasses import astuple, dataclass
from random import Random

# Location whitelist from the repository's lifecycle fixture.
LOCATIONS = (
    ("Bhubaneswar", "Odisha"), ("Cuttack", "Odisha"), ("Mumbai", "Maharashtra"), ("Pune", "Maharashtra"),
    ("Bengaluru", "Karnataka"), ("Chennai", "Tamil Nadu"), ("Kolkata", "West Bengal"),
    ("Hyderabad", "Telangana"), ("Jaipur", "Rajasthan"), ("Lucknow", "Uttar Pradesh"),
)
GROUPS = (
    ("daily", "Daily use", 80),
    ("monthly", "A few visits a month", 120),
    ("inactive", "Stopped using the app", 630),
    ("returning", "Returned after notice", 80),
    ("hold", "Legal hold", 20),
    ("rights", "Exercised a right", 70),
)


@dataclass(frozen=True, slots=True)
class Member:
    member_id: str
    street: str
    city: str
    state: str
    pincode: str
    birth_date: str
    spend_inr: int
    account_login_id: str
    wallet_token_balance: int
    legal_hold: bool

    @property
    def label(self) -> str:
        return f"Member {self.member_id[1:]}"

    def row(self) -> tuple[object, ...]:
        return astuple(self)


@dataclass(frozen=True, slots=True)
class Activity:
    member: Member
    group: str
    day: int  # Visit phase, last visit, or exercise-of-rights day, according to the group.

    def touch_on(self, day: int, return_day: int | None) -> str | None:
        if self.group == "rights" and day == self.day:
            return "rights"
        if day == 0 or self.group == "daily" or day == return_day:
            return "use"
        if self.group == "monthly" and day % 11 == self.day:
            return "use"
        if self.group in ("inactive", "returning") and day <= self.day and (self.day - day) % 7 == 0:
            return "use"
        return None


def make_roster() -> list[Activity]:
    """Return 1,000 example members in activity-group order."""
    random = Random(62027)
    roster = []
    for group, _, count in GROUPS:
        for offset in range(count):
            number = len(roster) + 1
            city, state = random.choice(LOCATIONS)
            member = Member(
                f"M{number:04d}", f"Street {random.randrange(1, 51)}-{number:04d}",
                city, state, f"{number:06d}",
                f"{random.randrange(1950, 2008):04d}-{random.randrange(1, 13):02d}-{random.randrange(1, 29):02d}",
                random.randrange(500, 50001), f"demo-login-{number:04d}", random.randrange(501), group == "hold",
            )
            day = 0
            if group == "monthly":
                day = random.randrange(11)
            elif group == "inactive" and offset >= 180:
                day = random.randrange(1, 181)
            elif group == "returning" and offset >= 20:
                day = random.randrange(1, 46)
            elif group == "rights":
                day = random.randrange(300, 551)
            roster.append(Activity(member, group, day))
    return roster
