"""Check today's (2026-04-20) tickets."""
import asyncio, sys
sys.path.insert(0, ".")

async def main():
    from sqlalchemy import text
    from database import get_session_factory, init_db
    await init_db()
    f = get_session_factory()
    async with f() as s:
        r = await s.execute(text("""
            SELECT t.ticket_id, t.created_at,
                   m.role, m.content, m.timestamp
            FROM tickets t
            JOIN messages m ON m.ticket_id = t.ticket_id
            WHERE t.created_at >= '2026-04-20 00:00:00'
            ORDER BY t.created_at, m.timestamp
        """))
        rows = r.fetchall()

        if not rows:
            print("Сегодня (20.04) тикетов не было.")
            return

        current_ticket = None
        ticket_count = 0
        for row in rows:
            if row.ticket_id != current_ticket:
                current_ticket = row.ticket_id
                ticket_count += 1
                print(f"\n{'='*70}")
                print(f"TICKET #{ticket_count}: {row.ticket_id}")
                print(f"Created: {row.created_at}")
                print(f"{'='*70}")

            role_label = "USER" if row.role == "user" else "BOT"
            content = row.content
            if len(content) > 600 and row.role == "bot":
                content = content[:600] + "..."
            print(f"\n[{role_label}]:")
            print(content)

        print(f"\n\n=== ИТОГО: {ticket_count} тикетов, {len(rows)} сообщений ===")

asyncio.run(main())
