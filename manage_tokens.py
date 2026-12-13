#!/usr/bin/env python3
"""Offline CLI for managing scoped MCP API tokens and emergency 2FA resets.

Usage:
    python -B manage_tokens.py --config config.json create --owner alice --name "Claude IDE" --scopes docs:read,docs:write --days 30
    python -B manage_tokens.py --config config.json update --id <token_id> --scopes docs:read,docs:write,assets:write --projects default,RTS
    python -B manage_tokens.py --config config.json list
    python -B manage_tokens.py --config config.json revoke --id <token_id>
    python -B manage_tokens.py --config config.json reset-totp --username alice
"""
import argparse
import os
import sys

from serve import load_config
import webdoc_auth
import webdoc_tokens


def main():
    parser = argparse.ArgumentParser(description="Manage WebDocs API/MCP tokens and emergency 2FA resets")
    parser.add_argument("--config", default=os.environ.get("WEBDOC_CONFIG"),
                        help="Path to config.json (or set WEBDOC_CONFIG)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create", help="Create a scoped MCP Bearer token")
    p_create.add_argument("--owner", required=True, help="Existing active username")
    p_create.add_argument("--name", required=True, help="Human label for this token")
    p_create.add_argument("--scopes", default="docs:read", help="Comma-separated scopes")
    p_create.add_argument("--days", type=float, default=30, help="Expiry in days")
    p_create.add_argument("--projects", default="", help="Optional comma-separated allowed project names")
    p_create.add_argument("--sources", default="", help="Optional comma-separated allowed source names")
    p_create.add_argument("--prefixes", default="", help="Optional comma-separated allowed '<source>/<dir>' prefixes")

    p_list = sub.add_parser("list", help="List API tokens")
    p_list.add_argument("--owner", default=None, help="Filter by owner username")

    p_update = sub.add_parser("update", help="Update an active API token's label, scopes, projects, sources, or prefixes")
    p_update.add_argument("--id", required=True, help="Token ID (12-char hex)")
    p_update.add_argument("--name", default=None, help="New human label for this token")
    p_update.add_argument("--scopes", default=None, help="Comma-separated scopes (replaces existing scopes)")
    p_update.add_argument("--projects", default=None, help="Comma-separated allowed project names (pass empty string to allow all)")
    p_update.add_argument("--sources", default=None, help="Comma-separated allowed source names (pass empty string to allow all)")
    p_update.add_argument("--prefixes", default=None, help="Comma-separated allowed '<source>/<dir>' prefixes (pass empty string to clear)")

    p_revoke = sub.add_parser("revoke", help="Revoke an API token by ID")
    p_revoke.add_argument("--id", required=True, help="Token ID (12-char hex)")

    p_reset = sub.add_parser("reset-totp", help="Emergency disable TOTP 2FA for a locked-out user")
    p_reset.add_argument("--username", required=True)

    args = parser.parse_args()
    if not args.config:
        parser.error("--config is required (or set WEBDOC_CONFIG)")
    cfg = load_config(args.config)["auth"]
    users = webdoc_auth.UserStore(cfg.users_file, cfg.pbkdf2_iterations, secret_key=cfg.secret_key())
    tokens = webdoc_tokens.TokenStore(cfg.tokens_file, max_days=cfg.max_token_days)

    if args.cmd == "create":
        rec = users.get(args.owner)
        if not rec or rec.get("disabled"):
            parser.error("no active user named '%s'" % args.owner)
        scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
        projects = [s.strip() for s in args.projects.split(",") if s.strip()] or None
        sources = [s.strip() for s in args.sources.split(",") if s.strip()] or None
        prefixes = [s.strip() for s in args.prefixes.split(",") if s.strip()] or None
        raw, info = tokens.create(
            rec["username"], args.name, scopes, created_by="cli",
            expires_days=args.days, projects=projects, sources=sources, path_prefixes=prefixes,
        )
        if not raw:
            parser.error(info)
        print("Token created (copy now; it will NOT be shown again):")
        print("  ID:      %s" % info["id"])
        print("  Owner:   %s" % info["owner"])
        print("  Scopes:  %s" % ", ".join(info["scopes"]))
        print("  Expires: %s" % info["expiresAt"])
        print("  Token:   %s" % raw)
        return

    if args.cmd == "list":
        rows = tokens.list_tokens(owner=args.owner)
        if not rows:
            print("(no tokens)")
            return
        for r in rows:
            status = "REVOKED" if r["revoked"] else ("EXPIRED" if r["expired"] else "ACTIVE")
            print("%s  %-7s  owner=%-16s  expires=%s  scopes=%s  name=%s" % (
                r["id"], status, r["owner"], r["expiresAt"], ",".join(r["scopes"]), r["name"]
            ))
        return

    if args.cmd == "update":
        kwargs = {"updated_by": "cli"}
        if args.name is not None:
            kwargs["name"] = args.name
        if args.scopes is not None:
            kwargs["scopes"] = [s.strip() for s in args.scopes.split(",") if s.strip()]
        if args.projects is not None:
            kwargs["projects"] = [s.strip() for s in args.projects.split(",") if s.strip()]
        if args.sources is not None:
            kwargs["sources"] = [s.strip() for s in args.sources.split(",") if s.strip()]
        if args.prefixes is not None:
            kwargs["path_prefixes"] = [s.strip() for s in args.prefixes.split(",") if s.strip()]
        info, err = tokens.update(args.id, **kwargs)
        if not info:
            parser.error(err)
        print("Token updated (changes apply immediately):")
        print("  ID:       %s" % info["id"])
        print("  Owner:    %s" % info["owner"])
        print("  Name:     %s" % info["name"])
        print("  Projects: %s" % (", ".join(info["projects"]) or "(all accessible)"))
        print("  Scopes:   %s" % ", ".join(info["scopes"]))
        if info["pathPrefixes"]:
            print("  Prefixes: %s" % ", ".join(info["pathPrefixes"]))
        return

    if args.cmd == "revoke":
        if not tokens.revoke(args.id):
            parser.error("token not found: " + args.id)
        print("Token %s revoked." % args.id)
        return

    if args.cmd == "reset-totp":
        if not users.get(args.username):
            parser.error("no such user: " + args.username)
        users.disable_totp(args.username)
        print("TOTP 2FA cleared for '%s'." % args.username)


if __name__ == "__main__":
    main()
