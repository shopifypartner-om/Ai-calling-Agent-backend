# set_store_password.py — one-off admin tool to set / reset a store's login password.
#
#   python set_store_password.py <store_id> <password>
#   python set_store_password.py --list          # show stores + whether a password is set
#
# Used to bootstrap logins before the email-based reset flow (Phase 3) is live.

import sys
from dotenv import load_dotenv
load_dotenv()                      # load DB_* etc. from .env (same as app.py)

import auth
import pg_database as pg


def main() -> int:
    pg.init_db()                   # connect + run migrations (sets is_available)
    if not pg.is_available():
        print("PostgreSQL not available — check DB_* settings in .env")
        return 1

    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    if args[0] == "--list":
        stores = pg.get_all_stores()
        if not stores:
            print("No stores. Run POST /api/stores/sync first.")
            return 0
        print(f"{'store_id':<16} {'password?':<10} {'email':<28} name")
        print("-" * 80)
        for s in stores:
            print(f"{str(s.get('store_id')):<16} "
                  f"{('yes' if s.get('has_password') else 'no'):<10} "
                  f"{str(s.get('email') or '-'):<28} "
                  f"{s.get('store_name') or ''}")
        return 0

    if len(args) < 2:
        print("Usage: python set_store_password.py <store_id> <password>")
        return 1

    store_id, password = args[0].strip(), args[1]
    store = pg.get_store(store_id)
    if not store:
        print(f"Store '{store_id}' not found. Run POST /api/stores/sync first, "
              f"or check the id with --list.")
        return 1

    pg.set_store_password(store_id, auth.hash_password(password))
    print(f"✅ Password set for store {store_id} ({store.get('store_name') or ''}).")
    print("   You can now log in at /login with this store id + password.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
