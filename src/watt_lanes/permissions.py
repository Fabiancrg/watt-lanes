"""Permission catalogue and evaluation.

A role is a set of permission names ("house:edit"), with wildcards: "*" (everything) and
"house:*" (every house permission). Permissions are either global (app-wide) or per house:

- a user's **global role** gives its global permissions, and its house permissions on **every house**
  when the role has all_houses set (Administrator, Accountant…);
- a **role on a house** (HouseGrant) gives its house permissions on that house only.

An API token's permissions are the intersection of its own list and its owner's.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# name: (label, group)
GLOBAL_PERMISSIONS: dict[str, tuple[str, str]] = {
    "users:manage": ("Manage users, their roles and house access", "Administration"),
    "groups:manage": ("Manage groups: their name, size and group managers", "Administration"),
    "roles:manage": ("Create and edit roles", "Administration"),
    "settings:manage": ("Single sign-on and security settings", "Administration"),
    "audit:read": ("Read the audit log", "Administration"),
    "tokens:manage": ("Manage API tokens (their access and houses)", "Administration"),
    "houses:manage": ("Add and delete houses", "Houses"),
    "sources:manage": ("Connect the data sources (Home Assistant) of every group", "Houses"),
    "prices:manage": ("Manage the market prices (zones, download)", "Houses"),
}
HOUSE_PERMISSIONS: dict[str, tuple[str, str]] = {
    "house:view": ("See the house, its devices, measurements and costs", "House"),
    "house:edit": ("Edit the house and its devices", "House"),
    "sensors:edit": ("Choose the sensors that measure the house's devices", "House"),
    "tariffs:edit": ("Edit the house's electricity contracts (tariffs)", "House"),
}
ALL_PERMISSIONS = {**GLOBAL_PERMISSIONS, **HOUSE_PERMISSIONS}


def matches(granted: set[str], permission: str) -> bool:
    return "*" in granted or permission in granted or f"{permission.split(':')[0]}:*" in granted


def expand(granted: set[str], catalogue: dict[str, tuple[str, str]]) -> set[str]:
    """The catalogue permissions a set of grants (with wildcards) covers."""
    return {p for p in catalogue if matches(granted, p)}


def valid_permission(name: str) -> bool:
    if name == "*" or name in ALL_PERMISSIONS:
        return True
    return name.endswith(":*") and any(p.startswith(name[:-1]) for p in ALL_PERMISSIONS)


@dataclass
class Grants:
    """What a request may do: global permissions, and house permissions (on all houses and/or per house)."""

    global_perms: set[str] = field(default_factory=set)
    all_houses: set[str] = field(default_factory=set)  # house permissions on every house
    per_house: dict[int, set[str]] = field(default_factory=dict)
    group_id: int | None = None  # the user's group
    group_manager: bool = False  # manages the houses and members of that group

    def has(self, permission: str) -> bool:
        return permission in self.global_perms

    def on_house(self, permission: str, house_id: int) -> bool:
        return permission in self.all_houses or permission in self.per_house.get(house_id, set())

    def houses_with(self, permission: str) -> set[int] | None:
        """House ids where the permission holds; None means every house."""
        if permission in self.all_houses:
            return None
        return {c for c, perms in self.per_house.items() if permission in perms}

    def restrict(self, allowed: set[str]) -> Grants:
        """Keep only the permissions an API token was given."""
        return Grants(
            global_perms={p for p in self.global_perms if matches(allowed, p)},
            all_houses={p for p in self.all_houses if matches(allowed, p)},
            per_house={c: {p for p in perms if matches(allowed, p)} for c, perms in self.per_house.items()},
            group_id=self.group_id,
        )

    def house_permissions(self, house_id: int) -> set[str]:
        return self.all_houses | self.per_house.get(house_id, set())


# Built-in roles: created at install and recreated at startup if missing
BUILTIN_ROLES: list[tuple[str, str, list[str], bool]] = [
    ("Administrator", "Everything, on every house", ["*"], True),
    ("Owner", "Runs the houses given to them: devices, sensors, tariffs", ["house:view", "house:edit", "sensors:edit", "tariffs:edit"], False),
    ("Viewer", "Sees the houses given to them, their measurements and costs", ["house:view"], False),
    ("Analyst", "Sees every house, its measurements and costs", ["house:view"], True),
]


def ensure_default_group(db: Any) -> None:
    """There is always a group for the first users and houses (created at install)."""
    from sqlalchemy import select

    from .models import Group

    if db.scalar(select(Group.id).limit(1)) is None:
        db.add(Group(name="Default", max_members=20))
        db.commit()


def ensure_builtin_roles(db: Any) -> None:
    import json

    from sqlalchemy import select

    from .models import Role

    existing = {r.name for r in db.scalars(select(Role))}
    for name, description, perms, all_houses in BUILTIN_ROLES:
        if name not in existing:
            db.add(Role(name=name, description=description, permissions=json.dumps(perms), all_houses=all_houses, builtin=True))
    db.commit()
