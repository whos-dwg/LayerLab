"""Behavior tests for conservative object routing and authorization boundaries."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1] / 'src/dwg-layer-standardizer'
sys.path.insert(0, str(PACKAGE))
from cadlayer.objects import classify, decisions, validate_object_actions

ALLOWED = {'A-wall','A-col','LA-wall','LA-door','LA-text','LA-dim','LA-hatch','LA-furn','LA-sanitary','RC-lighting'}

def obj(**kw):
    return dict(handle='ABC', source='1_新增隔間牆', type='LINE', context='model', **kw)

class ObjectRoutingTests(unittest.TestCase):
    def test_configured_scopes_and_targets_preserve_object_evidence_rules(self):
        standard = {
            'layers': [{'name': 'ExistingNotes'}, {'name': 'CeilingNotes'}],
            'recognition': {
                'object_existing_prefix': 'EXIST-',
                'object_ceiling_terms': ['OVERHEAD'],
                'object_targets': {'A-text': 'existingnotes', 'RC-text': 'CeilingNotes'},
            },
        }
        rows = decisions({'objects': [
            {**obj(), 'source': 'EXIST-PARTITION', 'type': 'TEXT', 'text': 'note'},
            {**obj(), 'source': 'OVERHEAD-01', 'type': 'TEXT', 'text': 'note'},
            {**obj(), 'source': 'OVERHEAD-01', 'type': 'LINE'},
            {**obj(), 'source': 'XREF|EXIST-01', 'type': 'TEXT', 'text': 'note'},
        ]}, standard)
        self.assertEqual([row['target'] for row in rows], ['ExistingNotes', 'CeilingNotes', None, None])

    def test_objects_cli_applies_raw_standard_and_writes_decisions(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / 'synthetic.dwg'
            source.write_bytes(b'synthetic native scanner fixture')
            standard_path = folder / 'standard.json'
            standard_path.write_text(json.dumps({
                'layers': [{'name': 'PROJECT-NOTES'}],
                'recognition': {'object_targets': {'LA-text': 'project-notes'}},
            }), encoding='utf-8')
            output = folder / 'review'
            native_inventory = {
                'filename': source.name,
                'sha256': sha256(source.read_bytes()).hexdigest(),
                'objects': [{**obj(), 'type': 'TEXT', 'text': '註記'}],
            }
            script = PACKAGE / 'scripts/run.py'
            argv = [str(script), 'objects', '--source', str(source), '--standard', str(standard_path),
                    '--out', str(output)]
            with patch.object(sys, 'argv', argv), redirect_stdout(StringIO()), \
                    patch('cadlayer.objects.scan_dwg', return_value=native_inventory) as scan:
                runpy.run_path(str(script), run_name='__main__')
            self.assertEqual(scan.call_args.args[2]['recognition']['object_targets'], {'la-text': 'PROJECT-NOTES'})
            receipt = json.loads((output / 'object-decisions.json').read_text(encoding='utf-8'))
            row, = receipt['objects']
            self.assertEqual((row['decision'], row['target']), ('map', 'PROJECT-NOTES'))
            self.assertTrue((output / 'object-results.html').is_file())

    def test_same_layer_routes_by_object_type(self):
        base = obj()
        text = {**base,'type':'TEXT','text':'隔間備註'}
        dim = {**base,'handle':'ABD','type':'DIMENSION'}
        self.assertEqual(classify(text,ALLOWED)[0],'LA-text')
        self.assertEqual(classify(dim,ALLOWED)[0],'LA-dim')
        self.assertIsNone(classify(base,ALLOWED)[0])

    def test_demolition_system_and_shared_contents_never_move(self):
        for source,context in [('0','model'),('Defpoints','model'),('x|wall','model'),('0_原有拆除','model'),('牆','block')]:
            self.assertIsNone(classify({**obj(),'source':source,'context':context,'type':'DIMENSION'},ALLOWED)[0])

    def test_closet_and_conflicting_block_are_not_building_doors(self):
        for name,source in [('拉門衣櫃','2_高櫃'),('推開門','6_插座點位')]:
            self.assertIsNone(classify({**obj(),'type':'INSERT','block_name':name,'source':source},ALLOWED)[0])

    def test_unknown_and_unsupported_targets_stay(self):
        self.assertIsNone(classify({**obj(),'type':'INSERT','block_name':'A$C123'},ALLOWED)[0])
        self.assertIsNone(classify({**obj(),'type':'INSERT','block_name':'推開門'},set())[0])

    def test_wall_geometry_requires_closed_straight_slender_polygon(self):
        g=dict(kind='polyline',closed=True,points=[[0,0],[100,0],[100,5],[0,5]],has_bulges=False)
        wall={**obj(),'type':'LWPOLYLINE','geometry':g}
        self.assertEqual(classify(wall,ALLOWED)[0],'LA-wall')
        for change in [dict(closed=False),dict(has_bulges=True),dict(truncated=True),dict(points=[[0,0],[5,0],[5,5],[0,5]])]:
            self.assertIsNone(classify({**wall,'geometry':{**g,**change}},ALLOWED)[0])

    def test_stale_duplicate_shared_and_nonstandard_decisions_rejected(self):
        original={**obj(),'type':'TEXT','text':'註記'}
        inventory={'objects':[original]}
        standard={'layers':[{'name':'LA-text'}]}
        decision={**original,'target':'LA-text','decision':'map'}
        validate_object_actions(inventory,standard,[decision])
        for rows in [[decision,decision],[{**decision,'handle':'BAD'}],[{**decision,'target':'invented'}],[{**decision,'type':'INSERT'}]]:
            with self.assertRaises(ValueError):validate_object_actions(inventory,standard,rows)
        shared={**original,'context':'block'}
        with self.assertRaises(ValueError):validate_object_actions({'objects':[shared]},standard,[{**shared,'target':'LA-text','decision':'map'}])

if __name__=='__main__':unittest.main()
