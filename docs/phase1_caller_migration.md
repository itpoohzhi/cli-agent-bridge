# Phase 1 — Миграция потребителей на резидентные маршруты

Документ фиксирует, какие потребители `claude-p-bridge` (`:9881`) и `muse-bridge` (`:9886`)
уже переведены на резидентные маршруты `stdio_resident` (`claude-p`, `muse`) внутри Universal
Hub (`:9882`) в рамках Фазы 1, а какие остаются вне репозитория и требуют отдельной
owner-авторизации (`HOST_AUTHORIZATION_REQUIRED`) перед выводом `:9881`/`:9886`
(см. [`docs/phase1_bridge_rollout.md`](phase1_bridge_rollout.md), Стадия D).

## Внутрирепозиторные потребители — уже мигрированы (Phase 1, волны W17–W21)

| Артефакт | Статус | Коммит |
|---|---|---|
| `providers.d/claude-p-bridge-http.yaml` | удалён | W17 |
| `fleet.json` | пересобран без выведенных узлов | W18 |
| `catalog.lock.json` | пересобран без выведенных узлов | W18 |
| `deploy/launchd/com.user.dsh-muse-bridge.plist` | удалён | W19 |
| `deploy/launchd/com.user.dsh-claude-p-bridge.plist` | удалён | W19 |
| `bridges/claude-p-bridge/DEPRECATED.md` | добавлен (read-only архив) | W20 |
| `bridges/muse-bridge/DEPRECATED.md` | добавлен (read-only архив) | W20 |
| `core/defaults.py` | порты `9881`/`9886` убраны из активных дефолтов | W21 |
| `core/stdio_resident/zero_canon_router.py` | `:9881` жёстко отклоняется (`retired_claude_bridge_port_9881`) | W21 |

Текущий активный маршрут для обоих потоков — резидентные провайдеры `claude-p` и `muse`
внутри `stdio_resident` на `:9882` (Universal Hub). Каталоги `bridges/claude-p-bridge/` и
`bridges/muse-bridge/` сохранены временно только как read-only архив для baseline monolith
ratchet — активная регистрация или повторное развёртывание через `launchd` из них запрещены.

## Внешние потребители — вне `cli-agent-bridge`, отдельный трек `HOST_AUTHORIZATION_REQUIRED`

Эти потребители находятся **за пределами данного репозитория**, их миграция не отслеживается
автоматикой Фазы 1 и требует отдельного owner-подтверждения перед Стадией D (вывод
`:9881`/`:9886`):

1. **`~/work/agents`** — профили и конфиги DSH (Droid/Claude Code и другие CLI-интеграции),
   которые могут явно указывать URL `:9881` (`claude-p-bridge-http`) или `:9886`
   (`muse-bridge`) в своих профилях (`~/.dsh/profiles/*/cordis.patch.yml` и аналогичные).
   Требуется ручная сверка каждого профиля на ссылки на выведенные порты перед Стадией D.
2. **`~/work/ai_harness/skils`** — скилл `bridge-fleet-rollout` и связанные конфиги панелей
   (`panel-backends`), которые могут содержать захардкоженные ссылки на standalone-сервисы
   `:9881`/`:9886` вместо резидентных маршрутов `:9882`. Требуется проверка и обновление SSOT
   этого скилла отдельным owner-авторизованным изменением вне данного репозитория.
3. **Живые `~/Library/LaunchAgents/com.user.dsh-*.plist`** — реальные загруженные launchd-юниты
   на хосте владельца (`com.user.dsh-claude-p-bridge.plist`, `com.user.dsh-muse-bridge.plist`),
   которые физически продолжают слушать `:9881`/`:9886`, пока не выгружены вручную
   (`launchctl bootout` / `launchctl unload`) в рамках Стадии D runbook'а. Из репозитория
   plist-файлы уже удалены (W19), но живая копия на хосте — отдельный артефакт, не
   синхронизируется автоматически.

**Правило Стадии D:** вывод standalone-сервисов `com.user.dsh-muse-bridge` (`:9886`) и
`com.user.dsh-claude-p-bridge` (`:9881`) выполняется только после явного подтверждения
(receipt) владельца, что все три категории внешних потребителей выше переведены на
резидентные маршруты `:9882`. Receipt хранится вне данного репозитория
(`~/work/backups/<дата>-phase1-thin-bg/`, см. runbook).

## Соглашение о путях

Все пути в этом документе и в связанном runbook'е — относительные к `$HOME` (`~/…`), без
захардкоженных абсолютных путей вида `/Users/<имя>/…`.
