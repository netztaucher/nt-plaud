# nt-plaud

> Automatische, lokale Sync-Pipeline für Plaud-Aufnahmen — **ohne Plaud-Minutenbudget, ohne Partner-API, funktioniert mit EU-/Consumer-Konten und speist [OpenPlod](https://github.com/RemiPelloux/OpenPlod) automatisch.**

[English version (README.md)](README.md)

## Warum?

Der direkte Bluetooth-Abruf vom Plaud-Recorder erfordert eine von Plaud signierte Partner-Identität (`plaud-device.json`), die für reguläre Consumer-Konten (und in der EU) nicht verfügbar ist.

`nt-plaud` löst das sauber:
1. Der Plaud-Recorder überträgt per Bluetooth an die offizielle Plaud-App (reiner Transportweg — **0 Plaud-KI-Minuten**).
2. `nt-plaud` ruft alle 15 Minuten über das offizielle [`@plaud-ai/cli`](https://www.npmjs.com/package/@plaud-ai/cli) neue Aufnahmen aus dem normalen Plaud-Konto ab.
3. Alles Weitere läuft **100 % lokal** auf deinem Mac oder Linux-Rechner:
   - **Prüfung** von Audiodauer (`ffprobe`) und SHA-256-Prüfsumme
   - **Lokale Transkription** mit `whisper.cpp` (`ggml-large-v3` + Silero-VAD, `-mc 0` gegen Wiederholungen, automatische Sprache)
   - **Atomare Ablage** (`*.part` + `fsync` + `rename`) in jedem lokalen oder synchronisierten Ordner (Nextcloud, Dropbox, Syncthing, iCloud usw.)
   - **Automatische Übergabe an OpenPlod** über dessen *Plaud Sync Folder* (inkl. Original-Zeitstempel und Plaud-Hardware-Markern in der `.ogg`-Datei)
   - **Optional:** Entstörte Anhör-Kopie mit [DeepFilterNet 3](https://github.com/Rikorose/DeepFilterNet) (transkribiert wird immer das unberührte Original)
   - **Optional:** Lokale Markdown-Zusammenfassung über jeden OpenAI-kompatiblen lokalen LLM-Server (LM Studio, Ollama, llama.cpp) inkl. automatischem Chunking für mehrstündige Aufnahmen
   - **Optional (macOS):** Aufgabe im Things-3-Eingang pro neuer Aufnahme

## Schnellstart (macOS)

```bash
brew install python ffmpeg whisper-cpp
git clone https://github.com/netztaucher/nt-plaud.git
cd nt-plaud
bash install.sh
```

Danach einmalig bei Plaud anmelden:
```bash
node "$HOME/Library/Application Support/nt-plaud/cli/node_modules/@plaud-ai/cli/dist/index.js" login
```

Konfiguration anpassen unter `~/Library/Application Support/nt-plaud/config.json` (Vorlage: [`config.example.json`](config.example.json)).

## Ablage: Sammlungen aus OpenPlod spiegeln (`plaud_archive.py`)

`plaud_archive.py` hält den Ablageordner in derselben Struktur wie die (verschachtelbaren) Sammlungen in OpenPlod: Aufnahmen in einer Sammlung liegen unter `<Ziel>/<Sammlung>/<Untersammlung>/<Aufnahme>/`, alle anderen unter `<Ziel>/<Jahr>/<Aufnahme>/`. Jeder Aufnahme-Ordner enthält alle Dateien der Aufnahme und eine maschinenlesbare Beschreibungsdatei (`schema: "nt-plaud/recording/1"`), die jede Datei mit ihrer Rolle benennt.

```bash
python3 plaud_archive.py --dry-run   # zeigt, was sich ändern würde, schreibt nichts
python3 plaud_archive.py             # echter Lauf
python3 plaud_archive.py --undo      # macht die Ordner-Verschiebungen des letzten Laufs rückgängig
```

Mit `archive.openplod.export_documents: true` stößt jeder Lauf zusätzlich OpenPlods eigenen Markdown-Export für Dokumente an. Als Dauerjob: Vorlage [`launchd/plaud-archive.plist.template`](launchd/plaud-archive.plist.template).

Einzelheiten, Garantien und Grenzen stehen im englischen [README](README.md#archive-mirror-openplod-collections-plaud_archivepy). Konfiguration im Block `archive` der `config.json`.

## Tests ausführen

```bash
python3 -m unittest discover -v
```

## Verwandte Projekte

- **[OpenPlod](https://github.com/RemiPelloux/OpenPlod)** — Lokale Desktop- & Mobile-App für Plaud-Aufnahmen (Wellenform-Player, Transkripte, Kapitelmarker, Suche und KI-Chat). Wenn OpenPlods *Plaud Sync Folder* auf `openplod.inbox_dir` von `nt-plaud` zeigt, landen neue Aufnahmen vollautomatisch und ohne Partner-API-BLE-Zugangsdaten in OpenPlod (siehe [OpenPlod Discussion #1](https://github.com/RemiPelloux/OpenPlod/discussions/1)).
- **[@plaud-ai/cli](https://www.npmjs.com/package/@plaud-ai/cli)** — Offizielles Plaud-CLI für den Abruf aus dem regulären Consumer-Konto.

## Lizenz

[MIT](LICENSE)
