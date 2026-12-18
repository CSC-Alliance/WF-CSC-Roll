"""Export a Kappa candidate layer map from an explicit archived active snapshot."""
import argparse
from hashlib import sha256
from pathlib import Path

from core.engine import Engine
from core.temp_snapshot import temp_log_session
from core.updates import LayoutUpdates
from research_kappa_projection import build as project
from research_kappa_all_seams import build as audit
from research_kappa_layer_view import build as render


def assemble(snapshot, collision, navigation, *, share_map=False):
    layout = Engine().assess(snapshot)
    if layout['status'] != 'topology_ready':
        raise ValueError(f'No verified active Kappa layout: {layout["status"]}')
    return assemble_layout(layout, collision, navigation, share_map=share_map)


def assemble_layout(layout, collision, navigation, *, share_map=False):
    digest = sha256(layout['layout_code'].encode('ascii')).hexdigest()
    projection = project(collision, layout=layout)
    seams = audit(navigation, layout=layout)
    projection['layout_sha256'] = seams['layout_sha256'] = digest
    if share_map:
        from research_kappa_repair_gap import supplement
        from research_kappa_share import build as share

        if layout['node'] != 'SolNode177' or layout['arbitration']:
            raise ValueError('Share-map supplement is verified only for ordinary Kappa')
        projection, counts = supplement(projection, seams, navigation, layout)
        page = share(projection, seams, layout=layout, navigation_supplement=any(counts.values()))
    else:
        page = render(projection, seams, layout=layout)
    return layout, projection, seams, page


def poll_preview(updates, collision, navigation, *, share_map=False):
    """Attach a candidate page only to a layout event, including the first one.

    A status-only event never requests deletion or replacement of an existing page.
    """
    event = updates.poll()
    if event is None or event['event'] != 'layout_updated':
        return event
    _, _, _, page = assemble_layout(event['layout'], collision, navigation, share_map=share_map)
    return {**event, 'page': page}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('snapshot', 'collision', 'navigation', 'output'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--temp-copy', action='store_true',
                        help='exercise the Windows TEMP lifecycle using the explicit offline source')
    parser.add_argument('--share-map', action='store_true', help='export the height-colored map with the audited navigation supplement')
    args = parser.parse_args()
    try:
        if args.temp_copy:
            engine = Engine()
            with temp_log_session(args.snapshot, engine.assess) as poller:
                event = poll_preview(LayoutUpdates(poller), args.collision, args.navigation, share_map=args.share_map)
                if event is None or 'page' not in event:
                    raise ValueError('No active Kappa preview produced from the temporary copy')
                page = event['page']
        else:
            _, _, _, page = assemble(args.snapshot, args.collision, args.navigation, share_map=args.share_map)
        with args.output.open('x', encoding='utf-8', newline='\n') as output:
            output.write(page)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f'Kappa replay: {exc}\n')


if __name__ == '__main__':
    main()
