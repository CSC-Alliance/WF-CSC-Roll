"""Serialize references for the optional, consumer-loaded room-model slices."""
import math
import re


_MAX_ROOMS = 512
_MAX_BANDS = 1024
_MAX_VALUE = 1_000_000
_ASSET = re.compile(r'/Lotus/Levels/GrineerGalleon/[A-Za-z0-9_]{1,96}')
_SHA256 = re.compile(r'[0-9a-f]{64}')


def scene_placements(catalog_sha256, rooms, bands):
    """Return bounded mesh references, or None without altering the base scene.

    The digest is the catalog's embedded sha256, not the hash of its JSON file.
    Rooms retain placement order (including repeated assets); a row-vector
    matrix maps (local X, Y, Z, 1) to spawn coordinates. The scene uses spawn
    X/Z directly; a base height bucket h is [2*h, 2*h+2) in spawn Y.
    No library I/O or geometry work happens here, and references alone are not
    evidence that any particular room has drawable slices in the loaded library.
    """
    if (not isinstance(catalog_sha256, str) or not _SHA256.fullmatch(catalog_sha256)
            or not 0 < len(rooms) <= _MAX_ROOMS or not 0 < len(bands) <= _MAX_BANDS):
        return None

    placements = []
    for room in rooms:
        asset, matrix = room.get('asset'), room.get('room_to_spawn')
        if not isinstance(asset, str) or not _ASSET.fullmatch(asset) or not _valid_matrix(matrix):
            return None
        placements.append({'asset': asset, 'matrix': [list(row) for row in matrix]})

    levels = {}
    for band in bands:
        height, level = band.get('height'), band.get('level')
        if (type(height) is not int or abs(height) > _MAX_VALUE or height in levels
                or level not in ('low', 'mid', 'high')):
            return None
        levels[height] = level
    return {'catalogSha256': catalog_sha256,
            'levels': [{'height': height, 'layer': levels[height]} for height in sorted(levels)],
            'rooms': placements}


def _valid_matrix(matrix):
    return (isinstance(matrix, (list, tuple)) and len(matrix) == 4
            and all(isinstance(row, (list, tuple)) and len(row) == 4 for row in matrix)
            and all(type(value) in (int, float) and abs(value) <= _MAX_VALUE and math.isfinite(value)
                    for row in matrix for value in row)
            and tuple(row[3] for row in matrix) == (0, 0, 0, 1))
