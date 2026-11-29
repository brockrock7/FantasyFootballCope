(function(){
  const host=document.getElementById('playoffScenarios'),data=D.playoff_scenarios;
  if(!host)return;
  const make=(tag,text,cls)=>{const node=document.createElement(tag);node.textContent=text;if(cls)node.className=cls;return node;};
  function render(){
    host.replaceChildren();
    if(!data){host.append(make('p','Weekly scenarios will appear after the next dashboard build.'));return;}
    host.append(make('p',`Week ${data.week} · ${data.note}`,'muted'));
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
          const parts=[];
          masks.forEach((mask,i)=>{
            if(mask===7)return;
            const [home,away]=data.matchups[i],h=teamAbbrev(home),a=teamAbbrev(away);
            if(home===row.team)parts.unshift(`${h} ${mask===1?'win':'loss'}`);
            else if(away===row.team)parts.unshift(`${a} ${mask===4?'win':'loss'}`);
            else parts.push(`${mask===1?h:a} win`);
          });
          const item=make('li',parts.join(' + ')||'Any results');
          const own=data.matchups.findIndex(pair=>pair.includes(row.team));
          if(own>=0&&masks[own]===7)item.append(make('small',` · Regardless of ${teamAbbrev(row.team)}’s result`,'muted'));
          list.append(item);
        });
        card.append(list);host.append(card);
      }
    }
    if(data.already?.length)host.append(make('p','Already secured by completed records: '+data.already.map(row=>`${teamAbbrev(row.team)} (${row.kind==='clinch'?'clinched':'eliminated'})`).join(' · '),'muted'));
  }
  render();
})();
