#!/usr/bin/env python3
"""Install one self-contained skill to an explicit skill directory; never overwrite."""
import argparse
from pathlib import Path
import re,shutil
ROOT=Path(__file__).resolve().parents[1]
def install(name,destination):
 if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*',name): raise ValueError('Invalid skill name')
 matches=list(ROOT.glob(f'plugins/*/skills/{name}/SKILL.md'))
 if len(matches)!=1: raise ValueError('Skill not found or ambiguous')
 target=Path(destination).expanduser()/name
 if target.exists() or target.is_symlink(): raise FileExistsError(f'Refusing to overwrite {target}')
 target.parent.mkdir(parents=True,exist_ok=True)
 shutil.copytree(matches[0].parent,target,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
 return target
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('skill');p.add_argument('--destination',required=True);a=p.parse_args()
 try: print(install(a.skill,a.destination))
 except (ValueError,OSError) as e: p.exit(1,f'Stopped: {e}\n')
