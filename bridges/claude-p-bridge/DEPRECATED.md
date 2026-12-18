# DEPRECATED — `claude-p-bridge` (выведен из эксплуатации в Phase 1)

Автономный сервис `claude-p-bridge` (`:9881`, `providers.d/claude-p-bridge-http.yaml`, `com.user.dsh-claude-p-bridge.plist`) выведен из эксплуатации в рамках Phase 1.

- **Активный маршрут:** весь трафик Claude обслуживается встроенным маршрутом `stdio_resident` (`claude-p`) внутри Universal Hub `:9882`.
- **Статус каталога:** директория временно сохранена исключительно как read-only архив для baseline monolith ratchet.
- **Ограничения:** активная регистрация или развёртывание через `launchd` запрещены.
