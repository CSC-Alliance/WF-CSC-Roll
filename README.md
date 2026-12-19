# WF-CSC-Roll

**Log-derived topology reconstruction · Local desktop rendering · Deterministic layout classification**

WF-CSC-Roll is the distribution repository for **WCR-Kappa**, CSC-Alliance's portable Windows x64 workbench for reconstructing candidate layouts from ordinary Warframe Kappa mission logs. It combines session-aware log ingestion, graph decoding, spatial placement, and configurable match notifications in a desktop workflow. Layouts are reconstructed from observed log data and bundled reference geometry, with their evidentiary limits preserved in the rendered result.

[Portable operating guide](便携使用说明.md) · [Illustrated feature reference](功能指引.html) · [Release notes](发行说明.txt) · [Repository license](LICENSE)

## Execution architecture

| Stage | Implementation | Responsibility |
| :--- | :--- | :--- |
| **Acquisition** | [Live capture](worker/core/live_capture.py), [snapshot reader](worker/core/snapshot.py) | Ingests an incrementally updated local log or a validated snapshot for single-pass analysis. |
| **Session extraction** | [Scanner](worker/core/scan.py), [desktop worker](worker/desktop/live_worker.py) | Interprets observed mission boundaries and dispatches the relevant input to the reconstruction pipeline. |
| **Topology decoding** | [Layout decoder](worker/core/lp_topology.py) | Decodes layout data into a graph representation suitable for room and connection analysis. |
| **Spatial reconstruction** | [Placement routines](worker/core/placement.py), [reconstruction engine](worker/core/engine.py) | Composes rigid transforms, relates room boundaries to bundled geometry, and identifies layouts and landmarks. |
| **Presentation** | `WCR-Kappa.exe` | Renders the reconstructed floor plan, rule annotations, session records, and exported images in the Windows desktop workbench. |
| **Notification** | Bundled audio assets and a local decoder | Applies independently configurable layout predicates, serializes playback, and retains the relationship between a notification and its mission record. |

## Capture and reconstruction semantics

| Mode | Input lifecycle | Application behavior |
| :--- | :--- | :--- |
| **Live monitoring** | Reads appended content from the selected local log, with non-overlapping polling and temporary read failures handled through retry. | Retains the last successful rendering while the next session is being resolved. Eligible layout predicates can enqueue a notification. |
| **Single-pass analysis** | Uses a verified temporary snapshot of the selected local archive and reclaims it after the import. | Reconstructs the candidate layout without playing live alerts. |

Room connectivity and rendered geometry are separate reconstruction outputs. A highlighted room can be supported by layout evidence even when a precise seam is unavailable. Historical records therefore retain their original evidence level, and unsupported seam geometry is left unmarked. Rule precedence prevents a more general match from duplicating a notification already delivered for its more specific counterpart.

## Portable runtime

Extract the complete distribution to a writable local directory on Windows x64 and start `WCR-Kappa.exe` as a standard user. The distribution includes the desktop and Python runtimes and relies on the accompanying files remaining alongside the executable. Select the default Warframe log or a local alternative in the workbench. The [operating guide](便携使用说明.md) documents the single-pass workflow, alert configuration, focus mode, annotations, and image export.

The public build's user interface has undergone no visual refinement or optimization and may differ from CSC-Alliance's internal build, and CSC-Alliance has no obligation to keep this repository synchronized with internal development in real time.

## Data boundary and community maintenance

The workbench reads the selected game log without modifying the original. Live analysis uses validated in-memory fragments. Single-pass snapshot files, local preferences, window state, custom audio, and mission history are runtime state under the distribution's local `data/` directory. They belong to the operator's installation. Public artifacts contain the distributable application, bundled reference geometry, and supporting components.

CSC-Alliance maintains this workbench as an unofficial contribution to the Warframe community. Its purpose is to make layout reconstruction inspectable and reproducible without requiring users to circulate their game logs or mission histories. Durable maintenance depends on separating portable binaries from per-installation state, preserving third-party notices, and checking parser changes against controlled fixtures.

A useful issue report identifies the application version, Windows version, capture mode, expected behavior, and a minimal sanitized reproduction. Keep original logs, workbench exports, and account-specific data local. Warframe and associated game assets belong to their respective rights holders.
