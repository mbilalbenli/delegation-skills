import json,unittest,re,tempfile,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from build_manifests import PROVIDERS,VERSION
from install_skill import install
class ReleaseCatalogTests(unittest.TestCase):
 def test_marketplaces(self):
  codex=json.loads((ROOT/'.agents/plugins/marketplace.json').read_text(encoding="utf-8")); claude=json.loads((ROOT/'.claude-plugin/marketplace.json').read_text(encoding="utf-8"))
  names={'dlg-'+s+v for s in PROVIDERS for v in ('','-yolo')};self.assertEqual({p['name'] for p in codex['plugins']},names);self.assertEqual({p['name'] for p in claude['plugins']},{n for n in names if not n.startswith('dlg-claude-')})
 def test_standalone_provider_layout(self):
  for skill,suffix in ((s,v) for s in PROVIDERS for v in ('','-yolo')):
   with self.subTest(skill=skill,suffix=suffix):
    folder=ROOT/'plugins'/('dlg-'+skill+suffix);self.assertEqual([p.name for p in (folder/'skills').iterdir() if p.is_dir()],[skill]);self.assertTrue((folder/'skills'/skill/'SKILL.md').exists());self.assertTrue((folder/'skills'/skill/'scripts/dlg_core.py').exists());self.assertEqual(json.loads((folder/'.codex-plugin/plugin.json').read_text(encoding="utf-8"))['version'],VERSION);self.assertEqual(json.loads((folder/'.muse-plugin/plugin.json').read_text(encoding="utf-8"))['capabilities']['skills'][0]['id'],skill)
 def test_install_isolated_and_no_overwrite(self):
  with tempfile.TemporaryDirectory() as td:
   for skill in PROVIDERS:
    target=install(skill,td); self.assertTrue((target/'SKILL.md').is_file()); self.assertTrue((target/'scripts/dlg_core.py').is_file());
    with self.assertRaises(FileExistsError): install(skill,td)
 def test_no_board_or_private_repo_metadata(self):
  self.assertFalse((ROOT/'plugins/dlg-board').exists()); self.assertFalse(any(p.is_symlink() for p in (ROOT/'plugins').rglob('*')))
  for p in (ROOT/'plugins').rglob('*.json'):
   self.assertNotIn('MBBe-Software/agent-skills',p.read_text(encoding="utf-8"))
 def test_skill_frontmatter_is_valid_yaml(self):
  # Unquoted YAML values may not contain ': ' or ' #'; strict clients reject the whole skill.
  files=list((ROOT/'plugins').glob('*/skills/*/SKILL.md'));self.assertEqual(len(files),2*len(PROVIDERS))
  for path in files:
   with self.subTest(path=path.parts[-4]):
    header=path.read_text(encoding="utf-8").split('---\n')[1]
    for line in header.splitlines():
     value=line.partition(': ')[2]
     if value[:1] not in ('"',"'"): self.assertNotRegex(value,r':(\s|$)|\s#')
if __name__=='__main__': unittest.main()
