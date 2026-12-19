"""For clinic staff. Run with: .venv\\Scripts\\python -m app.admin report

report              how the bot is doing
messages            messages waiting for staff
done ID             mark a message as handled
delete-data PHONE   delete one person's appointments and messages
"""
import argparse
import sys
from contextlib import closing

from app.agent import receptionist
from app.database import records


def report(conn):
    calls = conn.execute("SELECT * FROM calls ORDER BY id").fetchall()
    if not calls:
        print("No calls yet.")
        return
    replies = [c["avg_reply"] for c in calls if c["avg_reply"] is not None]
    handled = sum(bool(c["outcomes"]) for c in calls)
    print(f"Calls: {len(calls)}")
    print(f"Booked, changed, transferred or took a message: {handled}")
    print(f"Calls with errors: {sum(c['errors'] > 0 for c in calls)}")
    if replies:
        print(f"Average reply time: {sum(replies) / len(replies):.1f} s")
    print("\nLast 10 calls")
    for c in calls[-10:]:
        speed = f"{c['avg_reply']} s" if c["avg_reply"] is not None else "-"
        print(f"  {c['started']}  caller ..{c['caller']}  {c['seconds']:>4} s  {c['turns']} turns  "
              f"reply {speed}  errors {c['errors']}  {c['outcomes'] or 'no action'}")


def messages(conn):
    rows = conn.execute("SELECT * FROM messages WHERE done = 0 ORDER BY id").fetchall()
    for m in rows:
        print(f"[{m['id']}] {m['created']}  {m['name']}  {m['phone']}: {m['message']}")
    if not rows:
        print("No messages waiting.")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("report")
    commands.add_parser("messages")
    commands.add_parser("done").add_argument("id", type=int)
    commands.add_parser("delete-data").add_argument("phone")
    args = parser.parse_args()

    with closing(records.connect(receptionist.DB_PATH)) as conn:
        if args.command == "report":
            report(conn)
        elif args.command == "messages":
            messages(conn)
        elif args.command == "done":
            with conn:
                found = conn.execute("UPDATE messages SET done = 1 WHERE id = ?", (args.id,)).rowcount
            print("Marked as handled." if found else "Message not found.")
        else:
            print(f"Deleted {records.delete_person(conn, args.phone)} records.")


if __name__ == "__main__":
    main()
