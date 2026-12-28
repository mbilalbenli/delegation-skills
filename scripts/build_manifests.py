#!/usr/bin/env python3
"""Build versioned independent marketplace manifests from the public provider index."""
import json
from pathlib import Path
from yolo_variant import SUFFIX,generate
ROOT=Path(__file__).resolve().parents[1]
VERSION='2.1.1'
MARKET='delegation-skills'
REPO='https://github.com/mbilalbenli/delegation-skills'
PROVIDERS={
 'agy':('Antigravity','Delegate bounded work to Antigravity CLI and monitor the same session.'),
 'muse':('Muse Code','Delegate bounded work to Muse Code and monitor the same session.'),
 'codex':('Codex CLI','Delegate bounded work to Codex CLI and monitor the same session.'),
 'ds':('DeepSeek / OpenCode','Delegate bounded work through OpenCode and monitor the same session.'),
 'claude-headless':('Claude Code Headless','Delegate bounded noninteractive work to Claude Code and monitor the same session.'),
 'claude-bg':('Claude Code Background','Delegate bounded background work to Claude Code and monitor the same session.'),
}
def write(path, obj):
 path.parent.mkdir(parents=True,exist_ok=True)
 path.write_text(json.dumps(obj,indent=2,ensure_ascii=False)+'\n',encoding='utf-8',newline='\n')
def build():
 codex=[];claude=[]
 for skill in PROVIDERS: generate(ROOT,skill)
 variants=[(skill,yolo) for yolo in (False,True) for skill in PROVIDERS]
 for skill,yolo in variants:
  title,desc=PROVIDERS[skill]
  title+=' (Yolo)' if yolo else ' (Safe)'
  desc+=' Yolo: runs without approval prompts by default.' if yolo else ' Safe: keeps approval prompts and sandboxing by default.'
  name='dlg-'+skill+(SUFFIX if yolo else ''); folder=ROOT/'plugins'/name
  if not (folder/'skills'/skill/'SKILL.md').is_file(): raise FileNotFoundError(f'Incomplete plugin: {name}')
  base=dict(name=name,version=VERSION,description=desc,author={'name':'Muhammed Bilal Benli'},repository=REPO)
  codex_manifest={**base,'skills':'./skills/','interface':{'displayName':f'DLG · {title}','shortDescription':desc,'developerName':'Muhammed Bilal Benli','category':'Developer Tools','capabilities':['Read','Write'],'defaultPrompt':[f'Use dlg:{skill} to delegate a bounded task. Ask me which model to use if I have not specified one.']}}
  write(folder/'plugin.json',{'$schema':'https://antigravity.google/schemas/v1/plugin.json','name':name,'version':VERSION,'description':desc})
  write(folder/'.codex-plugin/plugin.json',codex_manifest)
  # A Claude-to-Claude worker is intentionally not exposed to Claude itself (avoids self-delegation loops).
  if not skill.startswith('claude-'):
   write(folder/'.claude-plugin/plugin.json',{**base,'skills':'./skills/'})
   claude.append(dict(name=name,source=f'./plugins/{name}',description=desc,version=VERSION))
  write(folder/'.muse-plugin/plugin.json',dict(schemaVersion=1,name=name,displayName=f'DLG · {title}',version=VERSION,description=desc,compat={'source':'native','manifestDir':'.muse-plugin'},capabilities={'skills':[{'id':skill,'path':f'skills/{skill}/SKILL.md'}],'commands':[],'hooks':[],'mcpServers':[],'reminders':[]}))
  codex.append({'name':name,'source':{'source':'local','path':f'./plugins/{name}'},'policy':{'installation':'AVAILABLE','authentication':'ON_USE'},'category':'Developer Tools'})
 write(ROOT/'.agents/plugins/marketplace.json',{'name':MARKET,'interface':{'displayName':'Delegation Skills'},'plugins':codex})
 write(ROOT/'.claude-plugin/marketplace.json',{'name':MARKET,'owner':{'name':'Muhammed Bilal Benli'},'metadata':{'description':'Independent monitored delegation skills','version':VERSION},'plugins':claude})
if __name__=='__main__': build()
