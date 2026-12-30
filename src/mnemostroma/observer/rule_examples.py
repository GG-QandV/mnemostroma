# SPDX-License-Identifier: FSL-1.1-MIT
"""What a standing rule of the user sounds like, and what only resembles one.

``learn_rules`` turns these sentences into weights with the installed embedder at every
start, so another embedder needs nothing here. More sentences are not better by
themselves: 160 invented ones raised the score on invented texts and brought five false
rules on 30 real messages. Measure on real ones before adding any.
"""

RULES = (
    # ru
    "Никогда не коммить напрямую в main.",
    "Всегда делай копию базы перед обновлением.",
    "Запрещено удалять данные без моего согласия.",
    "Правило: сначала тесты, потом пуш.",
    "Нельзя публиковать без проверки секретов.",
    "Запомни раз и навсегда: не включать GitHub Actions.",
    "Это принцип: агент ничего не пишет в память.",
    "Обязательно спрашивай разрешение перед установкой.",
    "Ни при каких условиях не печатай ключи в чат.",
    "С этого момента все ответы только на русском языке.",
    "Любая правка проходит аудит до отправки, без исключений.",
    "Полный прогон тестов только по моей команде.",
    "Мы никогда не храним пароли в открытом виде.",
    "В публичный репозиторий без моего да ничего не отправлять.",
    # uk
    "Ніколи не коміть напряму в main.",
    "Завжди роби копію бази перед оновленням.",
    "Заборонено видаляти дані без моєї згоди.",
    "Правило: спочатку тести, потім пуш.",
    "Не можна публікувати без перевірки секретів.",
    "Це принцип: агент нічого не пише в пам'ять.",
    "Обов'язково питай дозвіл перед встановленням.",
    "За жодних умов не друкуй ключі в чат.",
    # en
    "Never commit directly to main.",
    "Always make a copy of the database before an update.",
    "It is forbidden to delete data without my consent.",
    "Rule: tests first, then push.",
    "Do not ever publish without a scan for secrets.",
    "This is a principle: the agent writes nothing to memory.",
    "You must ask for permission before every installation.",
    "Under no circumstances print keys in the chat.",
)

NOT_RULES = (
    # ru
    "Почему поиск никогда не находит эту запись?",
    "Он всегда падает после перезапуска.",
    "Проверь, пожалуйста, почему тест красный.",
    "Решили взять Redis для очереди.",
    "Сервис запущен, ошибок нет.",
    "Что произойдёт, если демон упадёт?",
    "Добавь в отчёт таблицу с результатами.",
    "Не трогай пока этот файл, я его правлю.",
    "Сегодня закончим с поиском и отдохнём.",
    "Сколько записей в базе за неделю?",
    "Отлично, наконец заработало!",
    "Какое правило сработало в этом случае?",
    "Покажи список последних коммитов.",
    "Функция возвращает пустой список при ошибке.",
    "Мне нужно купить молоко и хлеб.",
    "Обязательно ли перезапускать службу после этого?",
    # uk
    "Чому пошук ніколи не знаходить цей запис?",
    "Він завжди падає після перезапуску.",
    "Перевір, будь ласка, чому тест червоний.",
    "Вирішили взяти Redis для черги.",
    "Сервіс запущено, помилок немає.",
    "Скільки записів у базі за тиждень?",
    "Додай у звіт таблицю з результатами.",
    "Нарешті все запрацювало!",
    # en
    "Why does the search never find this note?",
    "It always crashes after a restart.",
    "Please check why the test is red.",
    "We decided to take Redis for the queue.",
    "The service is running, there are no errors.",
    "How many notes are there for the week?",
    "Add a table with the results to the report.",
    "Finally everything works!",
)
