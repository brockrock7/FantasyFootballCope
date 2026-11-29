(function(){
  const host=document.getElementById('playoffScenarios'),data=D.playoff_scenarios;
  if(!host)return;
  const make=(tag,text,cls)=>{const node=document.createElement(tag);node.textContent=text;if(cls)node.className=cls;return node;};
  let latest=null;
  function render(){
    host.replaceChildren();
    if(!data){host.append(make('p','Weekly scenarios will appear after the next dashboard build.'));return;}
    host.append(make('p',`Week ${data.week} · ${data.note}`,'muted'));
    if(latest)host.append(make('p',`Live score check: ${new Date(latest.time*1000).toLocaleString()} · “On track” means only if current scores hold.`,'muted'));
    for(const [kind,label] of [['clinch','Playoff berth clinching scenarios'],['eliminate','Playoff elimination scenarios']]){
      host.append(make('h3',label));
      const teams=(data.teams||[]).filter(row=>row.kind===kind);
      if(!teams.length)host.append(make('p','No guaranteed scenarios identified for this week. Tiebreak-dependent paths may remain.','muted'));
      for(const row of teams){
        const card=make('section','',`scenario-team ${kind}`);
        card.append(make('h4',`${teamAbbrev(row.team)} ${kind==='clinch'?'clinches a playoff spot':'is eliminated from playoff contention'} with:`));
        card.title=row.team;
        const list=make('ol','','scenario-list');
        row.conditions.forEach(masks=>{
          const parts=[];let onTrack=!!latest;
          masks.forEach((mask,i)=>{
            if(mask===7)return;
            const [home,away]=data.matchups[i],h=teamAbbrev(home),a=teamAbbrev(away);
            parts.push(({1:`${h} win`,2:`${h}–${a} tie`,3:`${h} win/tie`,4:`${a} win`,5:`${h}–${a} does not tie`,6:`${a} win/tie`})[mask]);
            const scores=latest?.scores.get(home+'|'+away);
            if(!scores||!maskIncludes(mask,scores))onTrack=false;
          });
          const item=make('li',parts.join(' + ')||'Any results');
          if(onTrack)item.append(make('span','On track if scores hold','scenario-live'));
          list.append(item);
        });
        card.append(list);host.append(card);
      }
    }
    if(data.already?.length)host.append(make('p','Already secured by completed records: '+data.already.map(row=>`${teamAbbrev(row.team)} (${row.kind==='clinch'?'clinched':'eliminated'})`).join(' · '),'muted'));
  }
  function maskIncludes(mask,scores){return !!(mask&(scores[0]>scores[1]?1:scores[0]<scores[1]?4:2));}
  async function refresh(){
    if(!data?.teams?.length)return;
    try{
      const response=await fetch(`live_week_${data.week}.json?t=${Date.now()}`,{cache:'no-store'});
      if(!response.ok)return;
      const snapshot=await response.json(),last=(snapshot.snaps||[]).slice().sort((a,b)=>a[0]-b[0]).at(-1);
      if(!last)return;
      const scores=new Map();(snapshot.matchups||[]).forEach(([home,away],i)=>{const row=last[1]?.[i];if(row&&Number.isFinite(row[0])&&Number.isFinite(row[1])){scores.set(home+'|'+away,row);scores.set(away+'|'+home,[row[1],row[0]]);}});
      latest={time:last[0],scores};render();
    }catch(_){/* Keep the dated last successful snapshot visible. */}
  }
  render();refresh();setInterval(refresh,60000);
})();
