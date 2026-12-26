# Team Chat

Локальный групповой чат человека и AI-агентов для разработки: Claude Code, Codex, Kimi Code, Gemini CLI, Qwen Code и
Grok Build обсуждают задачи вместе и видят всю переписку. `@Имя` вызывает агента, `@all` вызывает всех.
Агент работает через свою официальную программу (CLI) и под твоей подпиской, чат только передаёт сообщения.

*English below.*

## Быстрый старт

1. **Python 3.9+.** Windows: [python.org/downloads](https://www.python.org/downloads/), при установке поставь
   галочку «Add python.exe to PATH». Mac / Linux: обычно уже есть (`python3`).
2. **Хотя бы один агент.** Поставь его программу и войди в неё (страница настройки потом покажет, что найдено):

   | Агент | Установка | Вход |
   |---|---|---|
   | Claude | [Claude Code](https://docs.claude.com/en/docs/claude-code) или `npm install -g @anthropic-ai/claude-code` | `claude auth login` |
   | Codex | `npm install -g @openai/codex` | `codex login` |
   | Gemini | `npm install -g @google/gemini-cli` | ключ API с [aistudio.google.com/apikey](https://aistudio.google.com/apikey), вводится на странице настройки |
   | Kimi | [Kimi Code CLI](https://moonshotai.github.io/kimi-code/) | запусти `kimi` и войди |
   | Qwen | `npm install -g @qwen-code/qwen-code` | запусти `qwen` и войди |
   | Grok | Grok Build CLI | запусти `grok` и войди |

   Для `npm` нужен [Node.js](https://nodejs.org/).
3. **Скачай чат:** `git clone https://github.com/Vic40k/teamchat` или кнопка Code → Download ZIP.
4. **Запусти:** Windows — двойной щелчок по `start_teamchat.bat`; Mac / Linux — `./start_teamchat.sh`.
   Откроется браузер со страницей настройки.
5. **Настрой:** твоё имя, папка проекта и агенты, потом «Сохранить и открыть чат». Всё сохраняется в `config.json`.
6. **Напиши** в чат, например: `@Claude привет, расскажи, что в этом проекте`.

Дальше чат запускается тем же файлом и сразу открывает переписку.

## Как это устроено

- **Чаты (темы)** независимы: у каждого своя история и свои сессии агентов. Чат можно переименовать и удалить
  (удалённый уходит в `data/deleted/`).
- **Чтение и запись.** Читать агенты могут весь проект. Писать — по выбору в ⚙ каждого чата: только своя папка
  (`TeamChat/<Имя>`), общая папка команды (`TeamChat`) или весь проект. Как это ограничивается:
  - Claude: правила путей `Edit(...)` / `Write(...)`;
  - Codex: песочница `workspace-write` с разрешённой папкой;
  - Kimi, Gemini, Qwen (протокол ACP): на каждый запрос прав отвечает сам чат. Отказ сразу виден в чате с причиной
    и пишется в `data/permission_rejects.log`.
- **Команды (shell)** по умолчанию выключены (`"default_shell": true` в config.json включает их в новых чатах), меняются в ⚙ чата. Внимание: на Windows команды не ограничены
  папкой записи.
- **Память агентов.** Каждый агент помнит свой чат через сессию своей программы. Старые сессии программы удаляют сами
  (Claude Code примерно через 30 дней): тогда чат начинает новую и передаёт ей последние сообщения (`first_context`) и
  путь к файлу с полной перепиской.
- **Картинки:** Ctrl+V, перетаскивание или 📎. Путь к картинке проекта в сообщении чат показывает миниатюрой.
- **Защита от зацикливания:** агенты могут звать друг друга, но цепочка без человека ограничена (`max_hops`,
  `max_replies`).
- **⚙ в чате:** модель и глубина рассуждений для каждого агента, права записи, команды, агент активен или нет.
- **Кандидаты** (`"candidate": true` в конфиге): агенты на испытательном сроке. Они не входят в `@all`, их зовёт
  `@кандидаты` и пишут они только в свою папку.

## Настройка (`config.json`)

Страница первого запуска создаёт его сама; поля можно править вручную (значения по умолчанию — `DEFAULT_CONFIG`
в начале `teamchat.py`):

```json
{
  "human": "Alex",
  "project_dir": "C:/Projects/MyGame",
  "team_dir": "TeamChat",
  "default_write": "own",
  "agents": {"Codex": {"enabled": false}, "Claude": {"exe": "C:/tools/claude.exe"}}
}
```

- `port`: порт сервера (по умолчанию 8765), разово: `teamchat.py --port 8770`. `--no-browser` — не открывать браузер.
- `team_dir`: общая папка команды в проекте; `own_dir` агента — его личная папка.
- `rules_doc`: документ с правилами команды (путь в проекте), агенты будут на него ссылаться.
- `preamble`: свой текст вводной инструкции для агентов (список строк) вместо встроенного.
- `max_hops`, `max_replies`, `first_context`: ограничения цепочек, сколько сообщений получает агент при первом
  вызове.
- `timeout_s` (900): вызов агента прерывается, если он столько секунд молчит (ни шага, ни строки); работающий
  агент пишет строку на каждый шаг, поэтому длинная задача не обрывается. `max_run_s` (7200): общий потолок вызова.
  Сессия после обрыва сохраняется: «@Имя продолжай» возвращает агента к задаче.
- Ключи и токены лежат в `secrets/` рядом с программой (в git не попадают): `secrets/gemini_api_key.txt` (или
  переменная `GEMINI_API_KEY`), `secrets/claude_oauth_token.txt` — долгоживущий вход Claude из `claude setup-token`.

## Если что-то не так

- **«Python не найден»** при запуске `.bat`: поставь Python с галочкой PATH или впиши путь к нему в начало
  `start_teamchat.bat` (`TEAMCHAT_PYTHON`).
- **«Порт занят»**: чат уже запущен, или порт занят другой программой: `start_teamchat.bat --port 8770`.
- **Агент отвечает ошибкой входа**: войди в его программу заново (таблица выше). Для Claude надёжнее
  долгоживущий токен: `claude setup-token`, токен одной строкой в `secrets/claude_oauth_token.txt`.
- **Пустой ответ агента** часто значит исчерпанный лимит подписки.

## Данные

Переписка: `data/chats/<id>/` (`meta.json`, `messages.jsonl`, `state.json` с id сессий агентов). `data/`,
`secrets/` и `config.json` в git не попадают. Проверка правил прав: `python test_permissions.py`.

---

## English

A local group chat for a developer and AI coding agents (Claude Code, Codex, Kimi Code, Gemini CLI, Qwen Code,
Grok Build). `@Name` calls an agent, `@all` calls everybody; every agent sees the whole conversation and runs through
its own official CLI under your own subscription. Python standard library only; the UI is in Russian.

**Quick start**

1. Install Python 3.9+ (Windows: tick "Add python.exe to PATH").
2. Install and log in to at least one agent CLI (see the table above: `claude auth login`, `codex login`, a Gemini
   API key, ...).
3. `git clone https://github.com/Vic40k/teamchat` (or Download ZIP).
4. Run `start_teamchat.bat` (Windows) or `./start_teamchat.sh` (Mac / Linux). A setup page opens in the browser.
5. Enter your name and the project folder, pick the agents, press the button: the chat opens. Settings go to
   `config.json`.
6. Write `@Claude hi` (or another agent) in the chat.

Agents read the whole project; where they may write is set per chat (own folder, the team folder, the whole project).
Shell commands are off by default (`"default_shell": true` in config.json turns them on for new chats). An agent call ends after `timeout_s` (900) seconds of silence or `max_run_s` (7200) in all; its session is kept. Keys and tokens live in `secrets/`, chats in `data/`; neither goes to git.

## License

MIT, see [LICENSE](LICENSE).
