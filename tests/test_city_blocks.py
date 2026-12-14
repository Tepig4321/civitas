import gzip
import json
from pathlib import Path
import tempfile
import unittest

import shapely as geo

from pipeline.city_blocks import CityIndex, build, city_geometry


def shape(record):
    return geo.MultiPolygon([(p[0], p[1:]) for p in record['p']])


def block(key, left, right):
    return dict(id=key, w=17, v=9, a=(right-left)*4,
                p=[geo.geometry.mapping(geo.box(left, 0, right, 4))['coordinates']])


class CityBlocks(unittest.TestCase):
    def test_released_los_angeles_blocks(self):
        # v0.7.0 atoms and the corresponding city rings clipped to a padded
        # bounding box. The old sampling rule took all or none of each atom.
        path = Path(__file__).parent / 'fixtures/geometry/city-boundaries.json'
        for row in json.loads(path.read_text()):
            with self.subTest(parent=row['parent']):
                rec = row['record']
                parts = CityIndex([dict(name=row['city'], d=row['d'])]).cut(rec)
                inside, outside = sorted(parts, key=lambda r: r['city'] is None)
                self.assertEqual(inside['city'], row['city'])
                self.assertIsNone(outside['city'])
                self.assertAlmostEqual(shape(inside).area / shape(rec).area, row['fraction'], places=6)
                self.assertAlmostEqual(shape(inside).intersection(shape(outside)).area, 0)
                rebuilt = shape(inside).union(shape(outside))
                self.assertLess(rebuilt.symmetric_difference(shape(rec)).area, 1e-9)
                for field in ['a', 'w', 'v']:
                    self.assertAlmostEqual(sum(p[field] for p in parts), rec[field])

    def test_holes_multiple_cities_and_stable_ids(self):
        cities = [dict(name='West', d='M 0,0 2,0 2,4 0,4 Z M 0.5,1 1.5,1 1.5,2 0.5,2 Z'),
                  dict(name='East', d='M 2,0 4,0 4,4 2,4 Z')]
        original = block('0003', 0, 4)
        pieces = CityIndex(cities).cut(original)
        self.assertEqual({p['city']: shape(p).area for p in pieces}, {'West': 7, 'East': 8, None: 1})
        self.assertEqual({p['blockId'] for p in pieces}, {'0003'})
        self.assertEqual(len({p['id'] for p in pieces}), 3)
        self.assertEqual(pieces, CityIndex(cities[::-1]).cut(original))
        self.assertAlmostEqual(shape(next(p for p in pieces if not p['city'])).area, 1)
        self.assertEqual(city_geometry(cities[0]['d']).area, 7)

    def test_build_keeps_source_and_invalidates_cached_cuts(self):
        with tempfile.TemporaryDirectory() as root:
            data = Path(root)
            blocks, geometry = data / 'blocks', data / 'geometry'
            blocks.mkdir()
            geometry.mkdir()
            manifest = blocks / 'manifest.json'
            source = blocks / 'atoms-a.json.gz'
            records = {'A|1': [block('1', 0, 1)], 'B|2': [block('2', 1, 3)], 'B|3': [block('3', 3, 4)]}
            source.write_bytes(gzip.compress(json.dumps({'parents': records}).encode()))
            before = source.read_bytes()
            manifest.write_text(json.dumps(dict(shards=[source.name], parents=dict.fromkeys(records, 0))))
            (geometry / 'manifest.json').write_text('{"cities":"cities.json"}')
            def run(x):
                path = f'M 0,0 {x},0 {x},4 0,4 Z'
                (geometry / 'cities.json').write_text(json.dumps(dict(records=[dict(name='Town', d=path)])))
                build(data)
                return json.loads(manifest.read_text())['cityCuts']
            cuts = run(2)
            self.assertEqual(cuts['whole'], {'Town': ['A|1']})
            self.assertEqual(cuts['mixed'], {'Town': ['B|2']})
            file = blocks / cuts['files'][0]
            self.assertEqual(set(json.loads(gzip.decompress(file.read_bytes()))['parents']), {'B|2'})
            mtime = file.stat().st_mtime_ns
            self.assertEqual(run(2), cuts)
            self.assertEqual(file.stat().st_mtime_ns, mtime)
            file.unlink()
            self.assertEqual(run(2), cuts)
            self.assertTrue(file.exists())
            self.assertEqual(run(3)['whole'], {'Town': ['A|1', 'B|2']})
            self.assertFalse(file.exists())
            self.assertEqual(before, source.read_bytes())
