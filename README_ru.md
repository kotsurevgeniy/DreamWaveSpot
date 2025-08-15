# Инструкция (максимально коротко)

1) Распакуй архив и открой терминал в папке проекта.
2) Создай окружение и поставь зависимости:
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
3) Создай .env и заполни:
   cp .env.example .env
   nano .env
   # вставь BOT_TOKEN и свой ADMIN_IDS (из @userinfobot)
4) Запуск:
   python3 app.py
5) Первичная настройка в чате с ботом:
   /set_inventory
   {"tour_single":20,"tour_tandem":2,"race_infl":6,"race_rigid":2}
   /add_ride
   sunrise 15.08 07:00 10
   sunset 15.08 18:15 12
   /add_training
   Интенсив TZ3–TZ4; 16.08 09:30; 8
