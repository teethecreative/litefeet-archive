/* Unified LiteFeet chronology — progressive public entries, attributed sources. */
(() => {
"use strict";
const root=document.querySelector("[data-unified-timeline]");
if(!root||typeof fetch!=="function")return;
const form=root.querySelector("[data-timeline-search]");
const list=root.querySelector("[data-timeline-list]");
const more=root.querySelector("[data-timeline-more]");
const state=root.querySelector("[data-timeline-state]");
const count=root.querySelector("[data-timeline-count]");
const empty=root.querySelector("[data-timeline-empty]");
const jump=root.querySelector("[data-timeline-jump]");
const yearSelect=root.querySelector("#timeline-year");
const current=root.querySelector("[data-timeline-current]");
let loadedYears=[];
let page=Math.max(1,Number(new URLSearchParams(location.search).get("page"))||1);
let hasMore=!more.hidden,busy=false,observer;
function addSources(parent,sources){
 const line=document.createElement("p");line.className="lfv-unified-source";
 sources.forEach((source,i)=>{if(i)line.append(document.createTextNode(" · "));
 const a=document.createElement("a");a.href=source.url;a.target="_blank";a.rel="noopener noreferrer";
 a.textContent=source.title+" ↗";line.append(a);});parent.append(line);
}
function make(entry){
 const row=document.createElement("article");row.className="lfv-unified-item";row.setAttribute("role","listitem");
 row.dataset.year=String(entry.sort_year||0);
 row.dataset.date=entry.date||"";
 row.dataset.future=String(Boolean(entry.date&&entry.date>new Date().toISOString().slice(0,10)));
 const axis=document.createElement("aside");axis.className="lfv-timeline-date";
 const year=document.createElement("strong");year.className="lfv-timeline-year";year.textContent=entry.sort_year||"Undated";
 const day=document.createElement("span");day.className="lfv-timeline-day";
 day.textContent=entry.kind==="record"&&entry.meta_parts ? [entry.meta_parts[1],entry.meta_parts[2]==="DATE UNKNOWN"?"":entry.meta_parts[2]].filter(Boolean).join(" ") : entry.period||"";
 axis.append(year,day);row.append(axis);
 const body=document.createElement("div");body.className="lfv-timeline-body";
 const meta=document.createElement("p");meta.className="lfv-unified-meta";
 if(Array.isArray(entry.meta_parts)&&entry.meta_parts.length){
  entry.meta_parts.slice(3).forEach((part,index)=>{
   if(index){const slash=document.createElement("span");slash.setAttribute("aria-hidden","true");slash.textContent="/";meta.append(slash);}
   const tag=document.createElement("span");tag.textContent=part;meta.append(tag);
  });
 }else{
  meta.textContent=String(entry.collection||"").toUpperCase();
 }
 body.append(meta);
 if(entry.kind==="chapter"||entry.kind==="milestone"||entry.kind==="era"){
  const details=document.createElement("details");details.className="lfv-unified-expand";
  const summary=document.createElement("summary");const heading=document.createElement("strong");heading.textContent=entry.title;
  const plus=document.createElement("span");plus.textContent="+";plus.setAttribute("aria-hidden","true");summary.append(heading,plus);details.append(summary);
  if(entry.kind==="chapter"){
    const intro=document.createElement("p");intro.className="lfv-unified-summary";intro.textContent=entry.summary;details.append(intro);
    (entry.detail||[]).forEach(part=>{const box=document.createElement("div");box.className="lfv-unified-evidence";
      const paragraph=document.createElement("p");paragraph.textContent=part.text;box.append(paragraph);addSources(box,part.sources||[]);details.append(box);});
  }else {if(entry.summary){const info=document.createElement("p");info.className="lfv-unified-summary";info.textContent=entry.summary;details.append(info);}if(entry.sources&&entry.sources.length)addSources(details,entry.sources);}
  body.append(details);
 } else {
  const h=document.createElement("h3");const link=document.createElement("a");link.href=entry.href;link.textContent=entry.title;h.append(link);body.append(h);
  if(entry.summary){const descr=document.createElement("p");descr.className="lfv-unified-summary";descr.textContent=entry.summary;body.append(descr);}
  const links=document.createElement("div");links.className="lfv-unified-row-links";
  const open=document.createElement("a");open.href=entry.href;open.textContent="VIEW RECORD →";links.append(open);
  if(entry.sources&&entry.sources.length){const moreSources=document.createElement("details");const su=document.createElement("summary");
    su.textContent="SOURCES ("+entry.sources.length+")";moreSources.append(su);addSources(moreSources,entry.sources);links.append(moreSources);}
  body.append(links);
 }
 row.append(body);return row;
}
async function load(next,replace){
 if(busy||(!hasMore&&!replace))return false;busy=true;more.disabled=true;state.textContent="LOADING RECORDS…";
 const data=new FormData(form),params=new URLSearchParams({page:String(next),q:String(data.get("q")||"").slice(0,120),collection:String(data.get("collection")||"all"),timeline:"1"});
 try{
  const response=await fetch("/archive/api/records?"+params.toString(),{credentials:"same-origin",headers:{Accept:"application/json"}});
  if(!response.ok)throw new Error("Timeline unavailable");
  const result=await response.json(),fragment=document.createDocumentFragment();
  (result.records||[]).forEach(item=>fragment.append(make(item)));
  if(replace)list.replaceChildren();list.append(fragment);
  page=result.page;hasMore=Boolean(result.has_more);more.hidden=!hasMore;
  updateYears(result.years);updateCurrent();
  empty.hidden=result.total!==0;count.textContent=result.total+" ENTRIES";
  state.textContent=hasMore?"SCROLL FOR MORE":"ALL RECORDS LOADED";
  if(replace){const url=new URL(location.href);url.searchParams.delete("page");
    params.get("q")?url.searchParams.set("q",params.get("q")):url.searchParams.delete("q");
    params.get("collection")!=="all"?url.searchParams.set("collection",params.get("collection")):url.searchParams.delete("collection");
    url.searchParams.delete("view");
    history.replaceState(null,"",url);}
  return true;
 }catch(_){state.textContent="COULD NOT LOAD RECORDS. TRY AGAIN.";more.hidden=false;hasMore=true;return false;}
 finally{busy=false;more.disabled=false;}
}
function updateYears(years){
 if(Array.isArray(years))loadedYears=years;
 else if(!loadedYears.length)loadedYears=[...new Set([...list.children].map(row=>Number(row.dataset.year||0)))];
 const previous=yearSelect.value;
 yearSelect.replaceChildren(new Option("Choose year",""));
 loadedYears.forEach(year=>yearSelect.add(new Option(year?String(year):"Undated",String(year))));
 if([...yearSelect.options].some(o=>o.value===previous))yearSelect.value=previous;
 jump.hidden=!loadedYears.length;
}
function updateCurrent(){
 const rows=[...list.children];
 const row=rows.find(el=>el.getBoundingClientRect().bottom>110)||rows[rows.length-1];
 current.textContent=row?"Viewing "+(Number(row.dataset.year)||"undated records"):"";
}
let jumping=false;
yearSelect.addEventListener("change",async()=>{
 const target=yearSelect.value;if(!target||jumping)return;
 jumping=true;yearSelect.disabled=true;
 try{
  let row=[...list.children].find(el=>el.dataset.year===target);
  if(!row&&page>1&&Number(target)>Number(list.firstElementChild?.dataset.year||0)){await load(1,true);row=[...list.children].find(el=>el.dataset.year===target);}
  while(!row&&hasMore){if(busy){await new Promise(resolve=>setTimeout(resolve,60));continue;}if(!await load(page+1,false))break;row=[...list.children].find(el=>el.dataset.year===target);}
  if(row)row.scrollIntoView({block:"start",behavior:matchMedia("(prefers-reduced-motion: reduce)").matches?"auto":"smooth"});
 }finally{jumping=false;yearSelect.disabled=false;}
});
let ticking=false;
window.addEventListener("scroll",()=>{if(!ticking){ticking=true;requestAnimationFrame(()=>{updateCurrent();ticking=false;});}},{passive:true});
try{updateYears(JSON.parse(root.dataset.timelineYears||"[]"));}catch(_){updateYears();}
updateCurrent();
more.addEventListener("click",()=>load(page+1,false));
form.addEventListener("submit",event=>{event.preventDefault();hasMore=true;load(1,true);});
if("IntersectionObserver" in window){observer=new IntersectionObserver(items=>{if(items.some(x=>x.isIntersecting)&&hasMore&&!busy&&!jumping)load(page+1,false);},{rootMargin:"160px 0px"});observer.observe(more);}
})();