"""Partition finished block shards against the very same paths the editor displays.

Original shards and point files stay intact for presets, block imports and incremental
builds. Only parents crossing a boundary need an alternate shard in the editor.
"""
import argparse
import gzip
import hashlib
import json
import math
from pathlib import Path

import shapely as geo


def polygons(g):
    if not g.is_empty:
        if g.geom_type == 'Polygon':
            yield g
        elif hasattr(g, 'geoms'):
            for item in g.geoms:
                yield from polygons(item)


def surface(g):
    if not g.is_valid:
        g = geo.make_valid(g)
    if g.geom_type in ('Polygon', 'MultiPolygon'):
        return g
    return geo.union_all(list(polygons(g)))


def city_geometry(path):
    # SVG rings use even-odd containment, including holes and islands inside holes.
    rings = []
    for chunk in path.split('M')[1:]:
        points = [tuple(map(float, pair.split(','))) for pair in chunk.replace('Z', ' ').split()]
        if len(points) >= 3:
            rings.append(surface(geo.Polygon(points)))
    result = geo.Polygon()
    for ring in sorted(rings, key=lambda g: -g.area):
        result = result.symmetric_difference(ring)
    return surface(result)


class CityIndex:
    def __init__(self, records):
        by_name = {}
        for record in records:
            by_name.setdefault(record['name'], []).append(city_geometry(record['d']))
        # Incorporated cities win any overlaps from display rounding. CDPs
        # still have statistics but aren't eligible for city painting.
        cdps = {r['name'] for r in records if r.get('cdp')}
        self.names = sorted(by_name, key=lambda name: (name in cdps, name))
        self.shapes = [geo.union_all(by_name[name]) for name in self.names]
        geo.prepare(self.shapes)
        self.tree = geo.STRtree(self.shapes)

    def cut(self, record):
        original = surface(geo.MultiPolygon([(p[0], p[1:]) for p in record['p']]))
        if not original.area:
            raise ValueError(f"Empty block geometry for {record['id']}")
        # Retry nearly coincident edges on a common precision grid, always
        # checking the result against the unsnapped input.
        for grid in (0, 1e-11, 1e-10, 1e-9):
            try:
                parts = self.partition(original, grid)
            except geo.errors.GEOSException:
                continue
            total = math.fsum(piece.area for _, piece in parts)
            if parts and math.isclose(total, original.area, rel_tol=1e-8, abs_tol=1e-12):
                break
        else:
            raise ValueError(f"City cut lost coverage for {record['id']}")
        if len(parts) == 1:
            return [dict(record, city=parts[0][0])]
        return fragments(record, parts, total)

    def partition(self, original, grid):
        rest = original
        parts = []
        for i in sorted(self.tree.query(original)):
            city = self.shapes[i]
            if city.covers(rest):
                parts.append((self.names[i], rest))
                rest = None
                break
            if city.disjoint(rest):
                continue
            inside = surface(rest.intersection(city, grid_size=grid))
            if inside.area:
                parts.append((self.names[i], inside))
                rest = surface(rest.difference(city, grid_size=grid))
                if not rest.area:
                    break
        if rest is not None and rest.area:
            parts.append((None, rest))
        return parts


def fragments(record, parts, total):
    out = []
    for name, piece in parts:
        # The old ID remains the fallback for legacy saves. City IDs do not
        # depend on polygon iteration order or the number of other cities.
        suffix = hashlib.sha256(name.encode()).hexdigest()[:16] if name else 'outside'
        coords = [geo.geometry.mapping(p)['coordinates'] for p in polygons(piece)]
        fraction = piece.area / total
        out.append(dict(id=f"{record['id']}:{suffix}", blockId=record['id'], city=name,
                        p=coords, **{k: record[k] * fraction for k in ('w', 'v', 'a')}))
    return out


def atomic_write(path, data):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_bytes(data)
    temp.replace(path)


def build(directory):
    """Upgrade one data/<state> or data/<state>-BG folder without raw inputs."""
    directory = Path(directory)
    blocks = directory / 'blocks'
    manifest_path = blocks / 'manifest.json'
    manifest = json.loads(manifest_path.read_bytes())
    geo_dir = directory / 'geometry'
    city_file = json.loads((geo_dir / 'manifest.json').read_bytes()).get('cities')
    if not city_file:
        if manifest.pop('cityCuts', None) is not None:
            atomic_write(manifest_path, json.dumps(manifest).encode())
        return
    raw = (geo_dir / city_file).read_bytes()
    digest = hashlib.sha256(Path(__file__).read_bytes())
    digest.update(raw)
    digest.update(json.dumps(manifest['parents'], sort_keys=True).encode())
    for name in manifest['shards']:
        digest.update(name.encode())
        with (blocks / name).open('rb') as shard:
            for chunk in iter(lambda: shard.read(1024 * 1024), b''):
                digest.update(chunk)
    stamp = digest.hexdigest()
    old = manifest.get('cityCuts', {})
    if old.get('stamp') == stamp and all((blocks / f).is_file() for f in old['files']):
        return
    index = CityIndex(json.loads(raw)['records'])
    whole, mixed, files, lookup = {}, {}, [], {}
    seen = set()
    for number, filename in enumerate(manifest['shards']):
        with gzip.open(blocks / filename, 'rt', encoding='utf-8') as f:
            units = json.load(f)['parents']
        boundary = {}
        for pid, records in units.items():
            if manifest['parents'].get(pid) != number or pid in seen:
                raise ValueError(f'Unexpected parent {pid} in {filename}')
            seen.add(pid)
            pieces = [piece for rec in records for piece in index.cut(rec)]
            if len({r['id'] for r in pieces}) != len(pieces):
                raise ValueError(f'Duplicate block ID in {pid}')
            names = {r['city'] for r in pieces}
            if len(names) == 1:
                name = names.pop()
                if name:
                    whole.setdefault(name, []).append(pid)
            elif names:
                for name in sorted(names - {None}):
                    mixed.setdefault(name, []).append(pid)
                boundary[pid] = pieces
                lookup[pid] = len(files)
        if boundary:
            name = f'city-{stamp[:16]}-{number}.json.gz'
            payload = json.dumps({'parents': boundary}, separators=(',', ':'), allow_nan=False).encode()
            atomic_write(blocks / name, gzip.compress(payload, compresslevel=6, mtime=0))
            files.append(name)
    if seen != manifest['parents'].keys():
        raise ValueError(f'Incomplete block shards in {directory}')
    manifest['cityCuts'] = dict(stamp=stamp, whole=whole, mixed=mixed, files=files, parents=lookup)
    atomic_write(manifest_path, json.dumps(manifest, separators=(',', ':')).encode())
    for path in blocks.glob('city-' + '[0-9a-f]' * 16 + '-[0-9]*.json.gz'):
        if path.name not in files:
            path.unlink()
    print(f'{directory.name}: {len(whole.keys() | mixed.keys())} places, {len(lookup)} boundary units')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories', nargs='+', type=Path)
    for folder in parser.parse_args().directories:
        build(folder)
