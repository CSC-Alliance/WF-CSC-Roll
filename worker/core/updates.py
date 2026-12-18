"""Project snapshot results onto current-layout events, without audio side effects."""
from .engine import VERTICAL_17


class LayoutUpdates:
    def __init__(self, poller):
        self.poller = poller
        self._last_layout = None
        self._active = False
        self._latest_marker = None

    def poll(self, *, vertical17_enabled=False, enabled_rules=()):
        update = self.poller.poll()
        status = update['status']
        if status in ('busy', 'throttled', 'unchanged'):
            return None
        if update.get('reset_baseline'):
            self._last_layout = None
            self._latest_marker = None
        result = update.get('result', {})
        if status != 'updated' or result.get('status') != 'topology_ready':
            if not self._active:
                return None
            self._active = False
            # Activity status is not a command to remove the last rendered map.
            return {'event': 'layout_inactive', 'reason': result.get('status', status)}
        key = tuple(result[k] for k in ('node', 'arbitration', 'generator', 'mission_marker', 'layout_code'))
        if self._active and key == self._last_layout:
            return None
        previous = self._last_layout
        marker = result['mission_marker']
        new_mission = self._latest_marker is not None and marker > self._latest_marker
        # Consume the marker even with monitoring disabled; enabling it later
        # must not alert for a round already observed.
        if self._latest_marker is None or new_mission:
            self._latest_marker = marker
        self._last_layout = key
        self._active = True
        event = {'event': 'layout_updated', 'new_layout': previous is not None and key != previous,
                 'layout': result}
        if new_mission:
            enabled = set(enabled_rules)
            if vertical17_enabled:
                enabled.add(VERTICAL_17)
            rules = list(dict.fromkeys(
                match['rule'] for match in result['matches'] if match['rule'] in enabled))
            if rules:
                event['alert'] = {'rule': rules[0], 'beeps': 3}
                if len(rules) > 1:
                    event['alert']['rules'] = rules
        return event
