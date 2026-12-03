# World Anime Bot (SQLite)

MongoDB olib tashlangan. Ma'lumotlar SQLite faylida saqlanadi.

## Render
- Service: Background Worker
- Build: `pip install -r requirements.txt`
- Start: `python main.py`
- Environment: `BOT_TOKEN`, `OWNER_ID`, `TIMEZONE=Asia/Tashkent`, `DB_PATH=/var/data/anime_world.db`
- Render Persistent Disk ulang va mount path ni `/var/data` qiling. Aks holda bepul worker qayta ishga tushganda ma'lumotlar yo'qolishi mumkin.

Botni majburiy va post kanallariga admin qiling. Admin panel: `/admin`.
