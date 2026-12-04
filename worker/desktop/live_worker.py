"""Stream Kappa live and Kappa/Ur archive scenes from completed TEMP snapshots.

The caller owns source selection and audio settings. Send stop followed by a
newline to cancel; closing stdin also stops continuous watches.
"""
import argparse
from functools import lru_cache, partial
from io import FileIO, SEEK_END
import json
import os
from pathlib import Path
import stat
from struct import Struct
import sys
from threading import Event, Thread
from time import monotonic
from xml.etree.ElementTree import ParseError

# Python's isolated mode (-I) omits the entry script's directory from sys.path.
WORKER_ROOT = Path(__file__).absolute().parents[1]
PORTABLE_ROOT = WORKER_ROOT.parent if WORKER_ROOT.name == 'worker' else None
sys.path.insert(0, str(WORKER_ROOT))

from core.engine import ASSETS, DIRECT_17, SPECIFIED_74, DIRECT_78, UPPER_78, VERTICAL_17, Engine
from core.live_capture import LiveCapture
from core.snapshot import ScanCancelled, is_disk_full
from core.temp_snapshot import local_path, local_stat, purge_expired_snapshots, temp_log_session, standard_worker_process
from desktop.mesh_detail_runtime import scene_placements
from desktop.prepare_native_maps import extract
from research_kappa_replay import assemble_layout


RULES = (VERTICAL_17, UPPER_78, DIRECT_78, DIRECT_17, SPECIFIED_74)
# Reviewed Galleon coverage for the Ur archive path. Ordinary Kappa retains
# its existing schema/catalog compatibility checks.
UR_ASSET_DIGESTS = (
    '555ea97ebe379af405adf10ce0e6cdc0b5e08306f7f74148a3ea929341006913',
    '2a1843b477bd7eb880d097a4d2d514e675fb270486564642dff43668d99bb705',
)
RECORD_SIZE = Struct('<I')
WAIT_REASONS = frozenset((
    'waiting_for_identity', 'waiting_for_layout', 'ambiguous_layout',
    'out_of_scope', 'special_arbitration_pending', 'unverified_kappa_generator',
    'unverified_layout',
))


class WorkerArguments(argparse.ArgumentParser):
    def error(self, _message):
        raise ValueError


def default_source():
    base = os.environ.get('LOCALAPPDATA')
    return local_path(Path(base) / 'Warframe' / 'EE.log') if base else None


def source_category(default, selected, opened):
    if selected == default:
        return 'default'
    if default is not None:
        # Classify aliases by the opened file identity. Do not open any other
        # log or resolve a default path through a network/reparse location.
        try:
            info = local_stat(default)
        except (OSError, ValueError):
            pass
        else:
            if stat.S_ISREG(info.st_mode) and os.path.samestat(opened, info):
                return 'default'
    return 'other'


def read_stop(stopped, stop_on_eof):
    try:
        # Use a raw pipe reader: shutdown can leave a daemon blocked on stdin,
        # but it must not hold a buffered I/O lock during interpreter teardown.
        with FileIO(sys.stdin.fileno(), 'rb', closefd=False) as stream:
            while line := stream.readline(64):
                if line.strip().lower() in (b'stop', b'quit', b'exit'):
                    stopped.set()
                    return
    except (AttributeError, OSError, ValueError):
        pass
    if stop_on_eof:
        stopped.set()


@lru_cache(maxsize=1)
def validate_assets(collision, navigation):
    catalog = json.loads((ASSETS / 'galleon.json').read_bytes())
    for index, path in enumerate((collision, navigation)):
        data = json.loads(path.read_bytes())
        if (data['schema_version'] != 1 or data['catalog_sha256'] != catalog['sha256']
                or not isinstance(data['rooms'], dict)
                or (index == 1 and data['asset'] != catalog['asset'])):
            raise ValueError
    if not (ASSETS.parent / 'tests' / 'vertical17.json').is_file():
        raise ValueError
    return catalog['sha256']


def state(event, reason):
    return {'event': event, 'reason': reason}


def render_map(layout, collision, navigation):
    if layout['node'] != 'SolNode177' or layout['arbitration']:
        raise ValueError('not an ordinary Kappa layout')
    _, projection, seams, page = assemble_layout(layout, collision, navigation, share_map=True)
    scene = extract('live', page)
    matched = {match['rule'] for match in layout['matches']}
    try:
        placements = scene_placements(validate_assets(collision, navigation), layout['rooms'], scene['bands'])
    except (OSError, ValueError, TypeError, KeyError):
        placements = None  # Optional detail evidence must not suppress a successful base scene.
    if placements is not None:
        scene['meshDetail'] = placements
    # The caller owns audio settings; always report every matched rule so the
    # desktop can alert for rounds observed before the user enabled a rule.
    return {'event': 'map', 'map': scene,
            'matched_rules': [rule for rule in RULES if rule in matched]}


LIVE_POLL_INTERVAL = 0.5
LIVE_SNAPSHOT_ERRORS = frozenset(('source_busy', 'source_missing', 'source_denied', 'snapshot_error', 'disk_full'))


def emit(event):
    print(json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(',', ':')), flush=True)


def watch(source, classify, engine, args, stopped):
    capture = LiveCapture(source, classify=classify, cancelled=stopped.is_set,
                          poll_interval=LIVE_POLL_INTERVAL)
    checkpoint = last_key = last_status = None
    current = {'status': 'waiting_for_identity'}
    generation = 0
    observed_generation = None
    catchup_end = None
    rewind = False

    def report_status(event, reason):
        nonlocal last_status
        value = (event, reason)
        if value != last_status:
            emit(state(event, reason))
            last_status = value

    def report_map(layout, source_category):
        nonlocal last_key, last_status
        if layout['status'] != 'topology_ready' or stopped.is_set():
            return False
        key = (generation, layout['anchor'], layout['mission_marker'])
        if last_key is not None and key <= last_key:
            return False
        last_key = key
        round_id = ':'.join(str(part) for part in key)
        matched = {match['rule'] for match in layout['matches']}
        emit({'event': 'decision', 'round_id': round_id,
              'matched_rules': [rule for rule in RULES if rule in matched]})
        try:
            result = render_map(layout, args.collision, args.navigation)
        except Exception:
            if not stopped.is_set():
                report_status('error', 'map_error')
            return False
        if stopped.is_set():
            return False
        result['source_category'] = source_category
        result['round_id'] = round_id
        emit(result)
        last_status = None
        return True

    if not stopped.is_set():
        emit({'event': 'ready'})
    while not stopped.is_set():
        earliest_next = monotonic() + LIVE_POLL_INTERVAL
        window = capture.poll(from_start=rewind)
        if stopped.is_set():
            break
        if window.status in ('ok', 'unchanged') and window.generation is not observed_generation:
            had_source = observed_generation is not None
            observed_generation = window.generation
            generation += 1
            checkpoint = last_key = catchup_end = None
            current = {'status': 'waiting_for_identity'}
            rewind = False
            if had_source:
                emit(state('source_reset', 'source_generation_changed'))
            if window.status == 'unchanged':
                report_status('waiting', current['status'])
        if window.status in LIVE_SNAPSHOT_ERRORS:
            report_status('error', window.status)
        elif window.status == 'ok':
            rows = []

            def collect(event):
                row = event['closed']
                if row is not None and row['status'] == 'identified':
                    rows.append(row)

            former = None if window.reset else checkpoint
            frontier = catchup_end  # Cleared above whenever the verified source generation changes.
            try:
                if frontier is not None:
                    # Freeze the historical cutoff at the first observation. New seed lines
                    # appended during recovery must not be treated as historical replay.
                    count = min(len(window.data), max(0, frontier - window.start))
                    candidate, latest = engine.assess_live_bytes(
                        window.data[:count], start=window.start, prefix=window.prefix,
                        checkpoint=former, cancelled=stopped.is_set)
                    if candidate is not None and count < len(window.data):
                        candidate, latest = engine.assess_live_bytes(
                            window.data[count:], start=window.start + count, checkpoint=candidate,
                            on_event=collect, cancelled=stopped.is_set)
                else:
                    # A verified new file captured from byte zero is not historical to this
                    # monitor. Preserve closed rounds in its first batch as well as the latest.
                    replay = generation > 1 and former is None and window.start == 0
                    candidate, latest = engine.assess_live_bytes(
                        window.data, start=window.start, prefix=window.prefix, checkpoint=former,
                        on_event=collect, cancelled=stopped.is_set, replay=replay)
            except (OSError, ValueError):
                report_status('error', 'snapshot_error')
            else:
                if candidate is None:
                    # Keep the old map and process BOF at the same rate, without replaying old alerts.
                    rewind = True
                    catchup_end = window.observed_end
                    report_status('waiting', 'waiting_for_identity')
                elif not stopped.is_set():
                    capture.commit(window)
                    rewind = False
                    checkpoint, current = candidate, latest
                    catchup_end = frontier if frontier is not None and window.end < frontier else None
                    if catchup_end is None:
                        recovering = last_status is not None and last_status[1] in LIVE_SNAPSHOT_ERRORS
                        rendered = False
                        for row in rows:
                            if stopped.is_set():
                                break
                            rendered |= report_map(engine.assess_record(row), window.source_category)
                        if not stopped.is_set():
                            rendered |= report_map(current, window.source_category)
                            reason = current['status']
                            if reason in WAIT_REASONS:
                                report_status('inactive' if rendered or last_key is not None else 'waiting', reason)
                            elif recovering and not rendered and last_status is not None and last_status[1] in LIVE_SNAPSHOT_ERRORS:
                                report_status('recovered', 'source_readable')
        elif window.status == 'unchanged' and last_status is not None and last_status[1] in LIVE_SNAPSHOT_ERRORS:
            if current['status'] in WAIT_REASONS:
                report_status('inactive' if last_key is not None else 'waiting', current['status'])
            else:
                report_status('recovered', 'source_readable')
        stopped.wait(max(0.0, earliest_next - monotonic()))


def archive_error_reason(error):
    if is_disk_full(error):
        return 'disk_full'
    if isinstance(error, FileNotFoundError):
        return 'file_missing'
    if getattr(error, 'winerror', None) in (32, 33):
        return 'file_locked'
    if isinstance(error, PermissionError):
        return 'file_access_denied'
    return 'snapshot_error'


def newest_first(candidates):
    # A length suffix lets us walk backward with only one record in memory.
    end = candidates.seek(0, SEEK_END)
    while end:
        end -= RECORD_SIZE.size
        candidates.seek(end)
        length, = RECORD_SIZE.unpack(candidates.read(RECORD_SIZE.size))
        end -= length
        candidates.seek(end)
        yield json.loads(candidates.read(length))


def archive_skip_reason(row, scope):
    if (scope == 'out_of_scope' or row['mode'] not in (None, 'MT_ARTIFACT')
            or (row['node'], row['arbitration']) not in (('SolNode177', False),)):
        return 'unsupported_scope'
    if (row['status'] == 'waiting_for_layout' and row['open_at_eof']
            and (not row['arbitration'] or row.get('host_launch_seen'))):
        return 'incomplete_mission'
    return 'insufficient_evidence'


def archive(source, default, engine, args, stopped, *, research=None):
    try:
        classify = partial(source_category, default, source)
        with temp_log_session(source, lambda _: None, cancelled=stopped.is_set,
                              raise_errors=True, classify=classify, portable_root=PORTABLE_ROOT) as poller:
            outcome = poller.poll()
            if stopped.is_set() or outcome['status'] == 'cancelled':
                return
            if outcome['status'] != 'updated':
                emit(state('error', 'snapshot_error'))
                return

            # The verified log now occupies snapshot.log. Reuse the vacant
            # pending slot for compact archive records under the same lease.
            with poller.pending.open('x+b') as candidates:
                def collect(sequence, row):
                    payload = json.dumps((sequence, row), separators=(',', ':')).encode('ascii')
                    candidates.write(payload)
                    candidates.write(RECORD_SIZE.pack(len(payload)))

                skipped_reasons = set()

                def observe_skip(row, scope):
                    skipped_reasons.add(archive_skip_reason(row, scope))

                if research is None:
                    scanned = engine.collect_archive(poller.snapshot, collect, cancelled=stopped.is_set,
                                                     on_skipped=observe_skip)
                else:
                    scanned = research.collect(poller.snapshot, collect, cancelled=stopped.is_set)
                candidates.flush()
                if not stopped.is_set():
                    render_archive(outcome['source_category'], scanned, candidates, engine, args, stopped,
                                   snapshot_sha256=poller.verified_sha256, skipped_reasons=skipped_reasons,
                                   research=research)
    except ScanCancelled:
        pass
    except BrokenPipeError:
        raise
    except (OSError, ValueError, RuntimeError) as error:
        if not stopped.is_set():
            emit(state('error', archive_error_reason(error)))


def render_archive(source_category, scanned, candidates, engine, args, stopped, *, snapshot_sha256=None,
                   skipped_reasons=None, research=None):
    reasons = set() if skipped_reasons is None else skipped_reasons
    target = getattr(args, 'detail_sequence', None)
    emit({'event': 'archive_begin', 'source_category': source_category, 'snapshot_sha256': snapshot_sha256})
    rendered = 0
    for sequence, row in newest_first(candidates):
        if stopped.is_set():
            return
        if target is not None and sequence != target:
            continue
        if research is not None:
            emit(research.map_event(row))
            rendered += 1
            continue
        layout = engine.assess_record(row, archive=True)
        if layout['status'] != 'topology_ready':
            reasons.add('insufficient_evidence')
            continue
        try:
            event = render_map(layout, args.collision, args.navigation)
        except (ValueError, KeyError, IndexError, ArithmeticError, ParseError):
            # Skip a layout that fails verified projection, not the whole read.
            reasons.add('insufficient_evidence')
            continue
        if stopped.is_set():
            return
        # The log's elapsed-time prefix is not an absolute timestamp. The
        # sequence indicates file order without exposing lines or layout codes.
        arbitration = layout['arbitration']
        metadata = {'node': layout['node'], 'mission_mode': row['mode'],
                    'map_name': 'Ur' if arbitration else 'Kappa',
                    'arbitration': arbitration, 'mode_scope': 'arbitration' if arbitration else 'kappa',
                    'generator': layout['generator'], 'sequence': sequence,
                    'outcome': row.get('outcome', 'unknown')}
        if 'elapsed_seconds' in row:
            metadata['elapsed_seconds'] = row['elapsed_seconds']
        event['metadata'] = metadata
        emit(event)
        rendered += 1
    if not stopped.is_set():
        result = {'event': 'archive_end', 'scanned': scanned, 'rendered': rendered,
                  'skipped': scanned - rendered}
        if rendered == 0 and target is None:
            # Prefer a verifiable clue about a potentially supported mission over an unrelated mission.
            result['reason'] = next((reason for reason in ('insufficient_evidence', 'incomplete_mission',
                                                           'unsupported_scope') if reason in reasons),
                                    'no_available_mission')
        emit(result)


def run(args, engine, *, research=None):
    stopped = Event()
    once = args.mode == 'once'
    default = default_source()
    source = local_path(args.source) if args.source is not None else default
    if source is None:
        raise ValueError('No local source configured')
    Thread(target=read_stop, args=(stopped, not once), daemon=True).start()
    if stopped.is_set():
        return
    if once:
        return archive(source, default, engine, args, stopped, research=research)

    # The source is never parsed; the live scanner only receives checked in-memory bytes.
    watch(source, partial(source_category, default, source), engine, args, stopped)


def main():
    sys.stdout.reconfigure(encoding='utf-8', newline='\n')
    if not standard_worker_process():
        emit(state('error', 'permissions_error'))
        return 1
    if sys.argv[1:] == ['--purge-expired-snapshots']:
        purge_expired_snapshots(portable_root=PORTABLE_ROOT)
        return 0
    parser = WorkerArguments(add_help=False, allow_abbrev=False)
    parser.add_argument('--mode', choices=('default', 'direct', 'once'), default='default')
    parser.add_argument('--source', type=Path)
    parser.add_argument('--detail-sequence', type=int)
    parser.add_argument('--research-corpus-scene', type=Path)
    for name in ('collision', 'navigation'):
        parser.add_argument(f'--{name}', type=Path, required=True)
    try:
        args = parser.parse_args()
        if (args.source is None and args.mode != 'default') or (
                args.detail_sequence is not None and (args.mode != 'once' or args.detail_sequence < 1)) or (
                args.research_corpus_scene is not None and args.mode != 'once'):
            raise ValueError
    except ValueError:
        emit(state('error', 'invalid_arguments'))
        return 2
    try:
        engine = Engine()
        validate_assets(args.collision, args.navigation)
        research = None
        if args.research_corpus_scene is not None:
            from desktop.research_corpus_archive import CorpusArchive

            research = CorpusArchive(args.research_corpus_scene)
    except (OSError, ValueError, TypeError, KeyError):
        emit(state('error', 'asset_error'))
        return 1
    try:
        run(args, engine, research=research)
    except BrokenPipeError:
        return 0
    except (OSError, ValueError) as error:
        emit(state('error', 'disk_full' if is_disk_full(error) else 'snapshot_error'))
        return 1
    except Exception:
        emit(state('error', 'worker_error'))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
