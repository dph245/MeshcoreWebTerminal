# MeshCore Web Terminal

## Projektstruktur und Tests

- `server/app.py` enthält das FastAPI-Backend mit SQLite-Persistenz und SSE für Live-Updates. Der Companion ist per TCP angebunden.
- Die Oberfläche liegt in `static/` und verwendet Vanilla-JavaScript ohne Buildschritt.
- Die Testbefehle und Voraussetzungen stehen im Abschnitt „Tests“ der `README.md`. Führe Playwright-Skripte aus `tests/` bei Bedarf separat aus. Simulierte Tests belegen das Verhalten der Anwendung, Funk- und Firmwareverhalten erfordern eine Geräteprüfung.

## Pflege dieser Datei

- Prüfe nach jedem Sprint eigenständig, welche bestätigten Erkenntnisse zu Architektur, Konventionen, Tests oder wiederkehrenden Stolperfallen zukünftige Arbeiten erleichtern.
- Ergänze oder präzisiere relevante Hinweise knapp und technisch nachvollziehbar. Verweise auf vorhandene Dokumentation, um Dopplungen zu vermeiden. Temporäre Fehler und Sprint-Protokolle gehören in die Sprint-Zusammenfassung.
- Prüfe vorhandene Hinweise auf Widersprüche und veraltete Angaben. Bewahre bestehende Anweisungen, solange sie gelten, und korrigiere oder entferne sie erst, wenn die Abweichung belegt ist.
- Erwähne Änderungen an `AGENTS.md` kurz in der Sprint-Zusammenfassung.
