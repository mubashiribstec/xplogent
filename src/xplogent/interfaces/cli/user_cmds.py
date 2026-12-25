"""``xplogent users``: people's logins from the server itself.

The way back in when the only admin forgot their password (Docker:
``xplogent-docker cli users reset-password NAME``). Changes apply at once; no restart.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import typer
from rich.console import Console

from xplogent.core import accounts

console = Console()
users_app = typer.Typer(help="People's dashboard logins and the shared key.")


def _do(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except accounts.AccountError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc


def _audit(action: str, target: str) -> None:
    from xplogent.interfaces.api.deps import audit_event

    audit_event(action, target=target, risk="high", actor="command line")


def _id(username: str) -> int:
    user = accounts.user_named(username)
    if user is None:
        console.print(f"[red]there is no login called {accounts.clean_username(username)}[/]")
        raise typer.Exit(1)
    return user["id"]


@users_app.command("list")
def list_cmd() -> None:
    """Everyone with a login."""
    people = accounts.list_users()
    for u in people:
        state = "" if u["active"] else "  (switched off)"
        console.print(f"{u['username']}  {u['role']}  {u['name']}{state}", highlight=False, markup=False)
    if not people:
        console.print("No logins yet: only the shared key opens the dashboard.")
    elif not accounts.shared_key_on():
        console.print("The shared key is switched off for the dashboard.")


@users_app.command("add")
def add_cmd(username: str, name: str = typer.Option("", help="The person's name."),
            admin: bool = typer.Option(False, "--admin", help="Can change settings, people and backups.")) -> None:
    """Add a login; prints a temporary password they change on first use."""
    password = accounts.temporary_password()
    user = _do(lambda: accounts.add_user(username, password, name=name, role="admin" if admin else "staff"))
    _audit("user_add", f"{user['username']} ({user['role']})")
    console.print(f"[green]added {user['username']}[/] ({user['role']}). Temporary password: {password}",
                  highlight=False)


@users_app.command("reset-password")
def reset_cmd(username: str) -> None:
    """Give someone a new temporary password (and switch their login on)."""
    user_id = _id(username)
    password = accounts.temporary_password()
    _do(lambda: accounts.update_user(user_id, active=True))
    _do(lambda: accounts.set_password(user_id, password, must_change=True))
    _audit("user_password_reset", accounts.clean_username(username))
    console.print(f"Temporary password for {accounts.clean_username(username)}: {password}", highlight=False)


@users_app.command("remove")
def remove_cmd(username: str) -> None:
    """Remove a login and sign that person out."""
    user_id = _id(username)
    gone = _do(lambda: accounts.delete_user(user_id))
    _audit("user_remove", gone["username"])
    console.print(f"[green]removed {gone['username']}[/]")


@users_app.command("shared-key")
def shared_key_cmd(state: str = typer.Argument(..., help="on or off")) -> None:
    """Switch the shared key on or off for the dashboard."""
    if state not in ("on", "off"):
        console.print("[red]say on or off[/]")
        raise typer.Exit(1)
    _do(lambda: accounts.set_shared_key(state == "on"))
    _audit(f"shared_key_{state}", "")
    console.print(f"The shared key is {state} for the dashboard.")
