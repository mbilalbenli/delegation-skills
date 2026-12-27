#!/usr/bin/env python3
"""Install one self-contained skill to an explicit skill directory; never overwrite."""
import argparse
from pathlib import Path
import re,shutil
ROOT=Path(__file__).resolve().parents[1]
def install(name,destination,yolo=False):
 if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*',name): raise ValueError('Invalid skill name')
 source=ROOT/'plugins'/f"dlg-{name}{'-yolo' if yolo else ''}"/'skills'/name
 if not (source/'SKILL.md').is_file(): raise ValueError('Skill not found')
 target=Path(destination).expanduser()/name
 if target.exists() or target.is_symlink(): raise FileExistsError(f'Refusing to overwrite {target}')
 target.parent.mkdir(parents=True,exist_ok=True)
 shutil.copytree(source,target,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
 return target
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('skill');p.add_argument('--destination',required=True);p.add_argument('--yolo',action='store_true',help='install the yolo variant');a=p.parse_args()
 try: print(install(a.skill,a.destination,a.yolo))
 except (ValueError,OSError) as e: p.exit(1,f'Stopped: {e}\n')
