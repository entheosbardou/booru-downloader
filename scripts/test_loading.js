// Deterministic browser behavior checks without a server or external packages.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=name=>fs.readFileSync(path.join(__dirname,'..','static',name),'utf8');
const flush=async()=>{for(let n=0;n<12;n++)await Promise.resolve()};
function runtime(extra={}){
 let now=0,id=0;const timers=new Map();
 const context=vm.createContext({AbortController,console,Date:class extends Date{static now(){return now}},
   setTimeout:(fn,delay)=>{timers.set(++id,{fn,due:now+delay});return id},clearTimeout:id=>timers.delete(id),
   URL:{createObjectURL:()=> 'blob:fixture',revokeObjectURL:()=>{}},
   MutationObserver:class{observe(){}},document:{getElementById:()=>({})},...extra});
 return {context,run:code=>vm.runInContext(code,context),async tick(ms){now+=ms;
   for(const [id,timer] of [...timers])if(timer.due<=now){timers.delete(id);timer.fn()}
   await flush();
 }};
}
function testScriptsInitializeInPageOrder(){
 const nodes=new Map();
 const node=id=>{
  if(!nodes.has(id))nodes.set(id,{value:'',options:[]});
  return nodes.get(id);
 };
 const rt=runtime({document:{getElementById:node},fetch:()=>new Promise(()=>{})});
 const scripts=[...source('index.html').matchAll(/<script src="\/static\/([^"]+)"><\/script>/g)];
 assert.ok(scripts.length>0);
 for(const [,name] of scripts)rt.run(source(name));
 assert.equal(node('check-collection-downloads').onclick.name,'checkCollectionDownloads');
 rt.run("state.collections=[{id:1,count:9,downloaded:6}];active='g-1';renderSelectedResultTotals()");
 assert.equal(node('count').textContent,'9 saved · 6 downloaded · 3 remaining');
 rt.run("state.searches=[{id:7,enabled:true,busy:false,complete:0,older_complete:1,refresh_pending:1}];active=7;setBusyControls()");
 assert.equal(node('resume').disabled,false);
 assert.equal(node('refresh').disabled,false);
 rt.run("state.searches[0].complete=1;state.searches[0].refresh_pending=0;setBusyControls()");
 assert.equal(node('resume').disabled,true);
}
async function testActivityUsesFullCountsAndSeparatePages(){
 const nodes=new Map(), requests=[], lists={};
 const element=()=>({value:'',options:[],dataset:{},children:[],classList:{toggle(){}},
  contains(){return false},append(...items){this.children.push(...items)},replaceChildren(){this.children=[]}});
 const node=id=>{
  if(!nodes.has(id))nodes.set(id,element());
  return nodes.get(id);
 };
 const rt=runtime({document:{getElementById:node,createElement:element},fetch:()=>new Promise(()=>{})});
 for(const [,name] of source('index.html').matchAll(/<script src="\/static\/([^"]+)"><\/script>/g))rt.run(source(name));
 const payload=page=>({
  activity_counted_at:1,
  activity:{queued:250001,running:10,done:26,error:1},
  activity_by_kind:{download:{queued:250000,running:10,done:25},crawl:{queued:1,done:1,error:1}},
  activity_pages:{download:{page,total_pages:6251},crawl:{page:1,total_pages:1}},
  bulk_downloads:[{id:7,label:'Large collection',status:'queueing',scanned:1200000,enqueued:1000000,already_saved:200000,already_queued:0,errors:0,unavailable_sources:0}],
  jobs:[{id:page,kind:'download'},{id:5,kind:'crawl'}]
 });
 Object.assign(rt.context,{lists,loadActivityFixture:async path=>{
  requests.push(path);
  const {activity,activity_by_kind,activity_counted_at,bulk_downloads,activity_pages,jobs}=payload(path.includes('download_page=2')?2:1);
  if(path==='/activity/summary')return {activity,activity_by_kind,activity_counted_at,bulk_downloads};
  return {activity_pages,jobs};
 }});
 rt.run(`renderJobList=(kind,jobs)=>{lists[kind]=jobs};refreshFailures=async()=>{};
   activityRequest=null;activitySummaryPending=null;api=loadActivityFixture`);
 await rt.run('refreshActivity()');
 assert.equal(node('download-activity-progress').max,250035);
 assert.equal(node('crawl-activity-progress').value,2);
 assert.equal(node('crawl-queue-next').disabled,true);
 const bulkRow=node('bulk-downloads').children[0];
 assert.equal(bulkRow.children[0].children[0].textContent,'Large collection');
 assert.match(bulkRow.children[0].children[2].textContent,/1,200,000 scanned/);
 assert.equal(bulkRow.children[1].textContent,'Cancel queueing');
 assert.deepEqual(lists.download.map(job=>job.id),[1]);
 assert.deepEqual(lists.crawl.map(job=>job.id),[5]);
 node('download-queue-next').onclick();
 await flush();
 assert.match(requests.at(-1),/download_page=2&crawl_page=1$/);
 assert.deepEqual(lists.download.map(job=>job.id),[2]);
 assert.equal(node('download-queue-previous').disabled,false);

 const goodSummary=node('download-activity-summary').textContent;
 Object.assign(rt.context,{failedRecordsFixture:async path=>{
  if(path.startsWith('/activity?'))throw Error('job page timed out');
  const {activity,activity_by_kind,activity_counted_at,bulk_downloads}=payload(2);
  return {activity,activity_by_kind,activity_counted_at,bulk_downloads};
 }});
 rt.run('api=failedRecordsFixture');
 await rt.run('refreshActivity()');
 assert.equal(node('download-activity-summary').textContent,goodSummary);
 assert.equal(node('activity-status').textContent,'');

 const batches=[], notices=[];
 const cursor={after:1000,through:1007};
 let queueAction='clear-queue';
 Object.assign(rt.context,{loadJobBatch:async(path,body)=>{
  if (path.startsWith('/activity')) return payload(2);
  assert.equal(path,`/jobs/${queueAction}?batch=1`);
  assert.equal(node('stop-downloads').disabled,true);
  assert.equal(node('clear-completed').disabled,true);
  batches.push(body.cursor);
  return body.cursor ? {cleared:7,cursor:null} : {cleared:1000,cancelled_bulk:1,cursor};
 },recordNotice:message=>notices.push(message)});
 rt.run('api=loadJobBatch;toast=recordNotice');
 await node('clear-queue').onclick();
 assert.deepEqual(batches,[null,cursor]);
 assert.match(notices[0],/1007 pending tasks removed.*1 bulk requests cancelled/);
 queueAction='clear-completed';
 batches.length=0;
 await node('clear-completed').onclick();
 assert.deepEqual(batches,[null,cursor]);
 assert.equal(notices[1],'1007 completed tasks cleared from activity.');
 await flush();
 let history=[8,9];
 Object.assign(rt.context,{clearBulkFixture:async path=>{
  if(path==='/bulk-downloads/8/dismiss'){
   history=[9];
   return {dismissed:1};
  }
  if(path==='/bulk-downloads/clear-history'){
   assert.equal(node('clear-bulk-history').disabled,true);
   history=[];
   return {dismissed:1};
  }
  assert.equal(path,'/activity/summary');
  const data=payload(2);
  data.bulk_downloads.push(...history.map(id=>({...data.bulk_downloads[0],id,status:'cancelled'})));
  return data;
 }});
 rt.run('api=clearBulkFixture');
 await rt.run('refreshActivitySummary()');
 assert.equal(node('clear-bulk-history').disabled,false);
 const bulkList=node('bulk-downloads');
 assert.equal(bulkList.children[1].children[1].textContent,'Dismiss');
 await bulkList.children[1].children[1].onclick();
 assert.deepEqual(history,[9]);
 assert.equal(bulkList.children.length,2);
 await node('clear-bulk-history').onclick({currentTarget:node('clear-bulk-history')});
 assert.deepEqual(history,[]);
 assert.equal(bulkList.children.length,1);
 assert.equal(bulkList.children[0].children[1].textContent,'Cancel queueing');
 assert.equal(node('clear-bulk-history').disabled,true);
 assert.equal(notices[2],'1 bulk request dismissed.');
}
const image=()=>({isConnected:true,src:'',addEventListener(){}});
const busy=()=>({ok:false,status:503,headers:{get:name=>name==='X-Preview-Busy'?'1':'60'},body:{cancel:async()=>{}}});
const success=()=>({ok:true,status:200,blob:async()=>({})});
async function testCooldown(){
 const calls=[];let failures=0;
 const rt=runtime({fetch:async url=>{calls.push(url);return url.includes('/1/')?busy():success()}});
 rt.run(source('media.js'));Object.assign(rt.context,{first:image(),second:image(),third:image(),failed:()=>failures++});
 rt.run('enqueuePreviewFallback(first,1,failed);enqueuePreviewFallback(second,2,failed);enqueuePreviewFallback(third,3,failed)');
 await flush();assert.equal(calls.length,3,'a cooldown must free a network slot');
 assert.equal(rt.context.second.src,'blob:fixture');assert.equal(rt.context.third.src,'blob:fixture');
 await rt.tick(59000);assert.equal(calls.length,3,'honor the full Retry-After interval');
 await rt.tick(1000);assert.equal(calls.length,4);assert.equal(failures,1,'end retries at the deadline');
}
async function testDetachedImage(){
 let signal,failures=0;
 const rt=runtime({fetch:(url,options)=>new Promise((resolve,reject)=>{signal=options.signal;signal.addEventListener('abort',()=>reject(Object.assign(Error(),{name:'AbortError'})))})});
 rt.run(source('media.js'));Object.assign(rt.context,{img:image(),failed:()=>failures++});
 rt.run('enqueuePreviewFallback(img,1,failed)');await flush();
 rt.context.img.isConnected=false;rt.run('cancelDetachedPreviews()');await flush();
 assert.equal(signal.aborted,true);assert.equal(failures,0,'detached cards must not report a failure');
 assert.equal(rt.run('previewActive'),0);
}
async function testRequestBodyTimeout(){
 const rt=runtime({fetch:async(url,options)=>({ok:true,json:()=>new Promise((resolve,reject)=>{
   options.signal.addEventListener('abort',()=>reject(Object.assign(Error(),{name:'AbortError'})))
 })})});
 rt.run(source('api.js'));const result=rt.run("api('/library',undefined,{timeout:50})");
 const check=assert.rejects(result,/timed out/);await flush();await rt.tick(50);await check;
}
async function testLongSearchResponseHasNoBrowserDeadline(){
 let finish,signal;
 const rt=runtime({fetch:async(url,options)=>{
  signal=options.signal;
  return {ok:true,json:()=>new Promise(resolve=>{finish=resolve})};
 }});
 rt.run(source('api.js'));
 const result=rt.run("api('/searches/7/posts/page?filter=tag&keepalive=1',undefined,{timeout:null})");
 await flush();
 await rt.tick(300000);
 assert.equal(signal.aborted,false);
 finish({posts:[{record_id:7}]});
 assert.equal((await result).posts[0].record_id,7);
 const failure=runtime({fetch:async()=>({ok:true,headers:{get:()=> '1'},json:async()=>({error:'Search failed'})})});
 failure.run(source('api.js'));
 await assert.rejects(failure.run("api('/searches/7/posts/page',undefined,{timeout:null})"),/Search failed/);
}
function browseRuntime(handlers){
 const nodes=new Map();const node=id=>{if(!nodes.has(id))nodes.set(id,{value:'',textContent:'',disabled:false,max:0,classList:{contains:()=>false,toggle(){},remove(){}}});return nodes.get(id)};
 const rt=runtime({$:node,active:7,postsRequest:0,perPage:48,resultSort:'post_newest',page:1,selected:new Set(),
  state:{settings:{}},current:[],renderKey:'',pageLoading:false,activeSearch:()=>({count:2}),activePath:id=>'/searches/'+id,
  hasSearch:()=>true,setBusyControls(){},renderPosts(){},renderLibrary(){},renderSavedCrawlSites(){},toast(){},api:handlers});
 rt.run(source('download_counts.js'));rt.run(source('browse.js'));rt.nodes=nodes;return rt;
}
async function testStalePageCancellation(){
 const pending=[];
 const rt=browseRuntime((url,body,options)=>{
  if(url.includes('/posts/count'))return Promise.resolve({total:1,total_pages:1,per_page:48});
  if(url.includes('/posts/status'))return Promise.resolve({posts:[]});
  return new Promise(resolve=>pending.push({resolve,signal:options.signal}))});
 const first=rt.run('loadPosts()');rt.context.active=8;const second=rt.run('loadPosts()');
 assert.equal(pending[0].signal.aborted,true);
 const page=id=>({page:1,posts:[{record_id:id}],more_on_page:false,has_next:false});
 pending[1].resolve(page(8));await second;pending[0].resolve(page(7));await first;
 assert.equal(rt.context.current[0].record_id,8,'late results cannot overwrite the chosen search');
}
async function testCollectionDownloadStatus(){
 const pending=[];
 const collection={children:[7,8]};
 let reloads=0;
 const rt=browseRuntime((url,body,{signal,timeout})=>new Promise((resolve,reject)=>{
  pending.push({url,body,signal,timeout,resolve,reject});
 }));
 rt.context.activeSearch=()=>typeof rt.context.active==='string'?collection:{};
 rt.context.activePath=()=>'/collections/'+rt.context.active.slice(2);
 rt.context.loadPosts=async()=>{reloads++};
 rt.context.active='g-1';
 rt.run('resetCollectionDownloadStatus()');
 const button=rt.nodes.get('check-collection-downloads'),status=rt.nodes.get('collection-download-status');
 assert.equal(pending.at(-1).body,undefined);
 pending.at(-1).resolve({status:'idle'});
 await flush();
 async function check(data,pattern){
  const request=rt.run('checkCollectionDownloads()');
  assert.equal(button.disabled,true);
  assert.equal(pending.at(-1).url,'/collections/1/download-check');
  assert.equal(JSON.stringify(pending.at(-1).body),'{}');
  pending.at(-1).resolve({status:'queued'});
  await request;
  assert.equal(status.textContent,'Download check queued.');
  await rt.tick(3500);
  assert.equal(pending.at(-1).body,undefined);
  pending.at(-1).resolve({status:'running'});
  await flush();
  assert.equal(status.textContent,'Checking collection downloads…');
  await rt.tick(3500);
  pending.at(-1).resolve({status:'done',...data,checked_files:3});
  await flush();
  assert.match(status.textContent,pattern);
  assert.match(status.textContent,/3 file locations checked/);
  assert.equal(collection.count,data.total);
  assert.equal(collection.downloaded,data.downloaded);
  assert.equal(button.disabled,false);
 }
 await check({total:5,downloaded:3,exhausted:true},/Last check · 3 of 5 downloaded · 2 remaining/);
 await check({total:5,downloaded:5,exhausted:false},/Last check · All saved posts downloaded.*Site searches unfinished/);
 await check({total:5,downloaded:5,exhausted:true},/Last check · Fully downloaded/);
 await check({total:0,downloaded:0,exhausted:true},/Last check · No saved posts/);
 assert.equal(reloads,4);
 const failed=rt.run('checkCollectionDownloads()');
 pending.at(-1).resolve({status:'failed',error:'Storage unavailable.'});
 await failed;
 assert.match(status.textContent,/^Could not check downloads. Storage unavailable/);
 const stale=rt.run('checkCollectionDownloads()');
 rt.context.active=7;
 rt.run('resetCollectionDownloadStatus()');
 assert.equal(pending.at(-1).signal.aborted,true);
 pending.at(-1).resolve({status:'queued'});
 await stale;
 assert.equal(status.textContent,'');
 const calls=pending.length;
 await rt.tick(3500);
 assert.equal(pending.length,calls,'navigating away stops status reads');
 rt.context.active='g-1';
 rt.run('resetCollectionDownloadStatus()');
 pending.at(-1).resolve({status:'running'});
 await flush();
 assert.equal(status.textContent,'Checking collection downloads…');
}
async function testDownloadFilterUpdatesResultsAndCounts(){
 const calls=[];
 let saved=false;
 const rt=browseRuntime(async (url,body)=>{
  calls.push(url);
  if(url.includes('/posts/status'))return {posts:[{record_id:7,downloaded:saved,queued:!saved}]};
  const params=new URL(url,'https://example.test').searchParams;
  assert.equal(params.get('download_state'),'not_downloaded');
  assert.equal(params.get('filter'),'blue_hair');
  if(url.includes('/posts/count'))return {total:saved?0:1,total_pages:1};
  return {posts:saved?[]:[{record_id:7}],more_on_page:false,has_next:false};
 });
 rt.run("$('download-filter').value='not_downloaded'; $('filter').value='blue_hair'");
 await rt.run('loadPosts()');await flush();
 assert.ok(calls[0].includes('/posts/page'));
 assert.equal(rt.context.current.length,1);
 assert.match(rt.nodes.get('browse-total').textContent,/1 matching results/);
 saved=true;
 await rt.run('refreshVisiblePostStatus()');await flush();
 assert.equal(rt.context.current.length,0);
 assert.match(rt.nodes.get('browse-total').textContent,/0 matching results/);
 assert.equal(calls.filter(url=>url.includes('/posts/count')).length,2);
}
async function testStoredDownloadTotalsRefreshWithoutCountingOrReloadingThePage(){
 let pageCalls=0;
 const found={count:10,downloaded:3};
 const rt=browseRuntime(async url=>{
  if(url==='/library'){found.downloaded=4;return {}}
  if(url.includes('/posts/status'))return {posts:[]};
  assert.ok(url.includes('/posts/page'),'a stored tally never calls the count endpoint');
  pageCalls++;
  return {posts:[{record_id:7}],more_on_page:false,has_next:true};
 });
 rt.context.activeSearch=()=>found;
 rt.run("$('download-filter').value='downloaded'");
 await rt.run('loadPosts()');
 assert.match(rt.nodes.get('browse-total').textContent,/3 matching results/);
 await rt.run('refresh()');
 assert.match(rt.nodes.get('browse-total').textContent,/4 matching results/);
 assert.equal(pageCalls,1);
}

async function testPendingDownloadCountDoesNotBlockRefreshOrNavigation(){
 const pages=[],counts=[];
 let revision=0;
 const rt=browseRuntime((url,body,options)=>{
  if(url==='/library')return Promise.resolve({tag_index:{ready:true,updated:++revision*30}});
  if(url.includes('/posts/status'))return Promise.resolve({posts:[]});
  if(url.includes('/posts/count'))return new Promise(resolve=>counts.push({resolve,signal:options.signal}));
  const page=Number(new URL(url,'https://example.test').searchParams.get('page'));
  pages.push(page);
  return Promise.resolve({posts:[{record_id:page}],more_on_page:false,has_next:true});
 });
 rt.run("$('download-filter').value='downloaded'; $('filter').value='blue_hair'");
 await rt.run('loadPosts()');
 assert.equal(counts.length,1);
 assert.equal(rt.nodes.get('next').disabled,false);
 await rt.run('refresh()');
 rt.context.page=2;
 await rt.run('loadPosts()');
 assert.deepEqual(pages,[1,1,2]);
 assert.equal(counts.length,1,'refresh and Next reuse the pending count');
 assert.equal(counts[0].signal.aborted,false);
 assert.equal(rt.context.current[0].record_id,2);
 counts[0].resolve({total:1,total_pages:1});
 await flush();
 assert.equal(rt.context.page,2,'a count snapshot does not send the browser to another page');
 assert.equal(rt.nodes.get('next').disabled,false,'the page response controls navigation');
 assert.match(rt.nodes.get('browse-total').textContent,/1 matching results/);
 rt.run("$('download-filter').value='not_downloaded'");
 await rt.run('loadPosts()');
 assert.equal(counts.length,2);
 rt.run("$('download-filter').value='downloaded'");
 await rt.run('loadPosts()');
 assert.equal(counts[1].signal.aborted,true);
 counts[1].resolve({total:999,total_pages:99});
 await flush();
 assert.match(rt.nodes.get('browse-total').textContent,/Counting matching results/);
}
async function testSectionsLoadIndependently(){
 const calls=[];
 // The total never answers, yet the grid still renders and the load completes.
 let rt=browseRuntime((url,body,options)=>{calls.push(url);
  if(url.includes('/posts/count'))return new Promise(()=>{});
  if(url.includes('/posts/status'))return Promise.resolve({posts:[]});
  return Promise.resolve({page:1,posts:[{record_id:5}],more_on_page:false,has_next:true})});
 await rt.run('loadPosts()');
 assert.equal(rt.context.current[0].record_id,5,'results must not wait for the total');
 assert.ok(calls.some(u=>u.includes('/posts/page'))&&calls.some(u=>u.includes('/posts/count')),'page and total use separate requests');
 assert.equal(rt.nodes.get('browse-total').textContent,'Counting matching results…');
 assert.equal(rt.nodes.get('next').disabled,false,'next is allowed from the page response alone');
 // A failed total is reported in its own place and leaves the grid usable.
 rt=browseRuntime(url=>{
  if(url.includes('/posts/count'))return Promise.reject(Error('slow'));
  if(url.includes('/posts/status'))return Promise.resolve({posts:[]});
  return Promise.resolve({page:1,posts:[{record_id:6}],more_on_page:false,has_next:false})});
 await rt.run('loadPosts()');await flush();
 assert.equal(rt.context.current[0].record_id,6);
 assert.match(rt.nodes.get('browse-total').textContent,/Total unavailable/);
 // A failing status request must not break or block the grid either.
 rt=browseRuntime(url=>{
  if(url.includes('/posts/count'))return Promise.resolve({total:1,total_pages:1,per_page:48});
  if(url.includes('/posts/status'))return Promise.reject(Error('status down'));
  return Promise.resolve({page:1,posts:[{record_id:7,status_pending:true}],more_on_page:false,has_next:false})});
 await rt.run('loadPosts()');await flush();
 assert.equal(rt.context.current[0].record_id,7);
 assert.match(rt.nodes.get('browse-total').textContent,/1 matching results/);
}
async function testTagCountAfterRender(){
 const calls=[];
 let resolvePage,resolveCount;
 const rt=browseRuntime((url,body,options)=>{
  calls.push(url);
  if(url.includes('/posts/count')||url.includes('/posts/page')){
   assert.equal(options.timeout,null);
   assert.ok(url.includes('keepalive=1'));
  }
  if(url.includes('/posts/count')){
   assert.equal(rt.context.current[0]?.record_id,7,'cards must be rendered before counting');
   assert.ok(calls.includes('render'));
   return new Promise(resolve=>{resolveCount=resolve});
  }
  if(url.includes('/posts/status'))return Promise.resolve({posts:[]});
  return new Promise(resolve=>{resolvePage=resolve});
 });
 rt.context.renderPosts=()=>calls.push('render');
 rt.run("$('filter').value='blue_hair'");
 const pageData={posts:[{record_id:7}],more_on_page:false,has_next:true};
 const first=rt.run('loadPosts()');
 assert.equal(calls.filter(url=>url.includes('/posts/count')).length,0);
 resolvePage(pageData);
 await first;
 assert.equal(calls.filter(url=>url.includes('/posts/count')).length,1);
 assert.equal(rt.nodes.get('browse-total').textContent,'Counting matching results…');
 assert.equal(rt.nodes.get('next').disabled,false);
 resolveCount({total:49,total_pages:2,per_page:48});
 await flush();
 assert.match(rt.nodes.get('browse-total').textContent,/49 matching results/);
 rt.context.page=2;
 const second=rt.run('loadPosts()');
 resolvePage(pageData);
 await second;
 assert.equal(calls.filter(url=>url.includes('/posts/count')).length,1);
 assert.equal(rt.nodes.get('next').disabled,true);
}
async function testFailedPageWaitsForManualRetry(){
 let pageCalls=0;
 const rt=browseRuntime(url=>{
  if(url.includes('/posts/count'))return Promise.resolve({total:1,total_pages:1});
  if(url.includes('/posts/status'))return Promise.resolve({posts:[]});
  if(++pageCalls===1)return Promise.reject(Error('query timed out'));
  return Promise.resolve({posts:[{record_id:7}],more_on_page:false,has_next:false});
 });
 rt.run("$('filter').value='filter'");
 await assert.rejects(rt.run('loadPosts()'),/query timed out/);
 rt.context.state.tag_index={updated:90};
 assert.equal(rt.run('shouldRefreshPosts()'),false,'library changes must not retry the failed page');
 await rt.run('loadPosts()');
 assert.equal(rt.context.current[0].record_id,7,'an explicit retry can recover');
 assert.equal(pageCalls,2);
}
async function testLibraryRefreshPreservesSearchAndCount(){
 let pageCalls=0,countCalls=0,indexRevision=0,finishPage,finishCount,pageSignal,countSignal;
 const rt=browseRuntime((url,body,options)=>{
  if(url==='/library')return Promise.resolve({tag_index:{ready:true,updated:++indexRevision*30}});
  if(url.includes('/posts/status'))return Promise.resolve({posts:[]});
  if(url.includes('/posts/count')){
   countCalls++;
   countSignal=options.signal;
   return new Promise(resolve=>{finishCount=resolve});
  }
  pageCalls++;
  pageSignal=options.signal;
  return new Promise(resolve=>{finishPage=resolve});
 });
 rt.run("$('filter').value='filter'");
 const first=rt.run('loadPosts()');
 await rt.run('refresh()');
 assert.equal(pageCalls,1);
 assert.equal(pageSignal.aborted,false);
 finishPage({posts:[{record_id:7}],more_on_page:false,has_next:true});
 await first;
 await rt.run('refresh()');
 assert.equal(indexRevision,2,'library metadata can refresh while results are loading');
 assert.equal(pageCalls,1);
 assert.equal(countCalls,1);
 assert.equal(countSignal.aborted,false);
 finishCount({total:49,total_pages:2});
 await flush();
 assert.match(rt.nodes.get('browse-total').textContent,/49 matching results/);
 assert.equal(rt.run('shouldRefreshPosts()'),true,'the changed library can refresh after the count finishes');
}
(async()=>{
 testScriptsInitializeInPageOrder();
 await testActivityUsesFullCountsAndSeparatePages();
 await testCooldown();await testDetachedImage();await testRequestBodyTimeout();await testStalePageCancellation();await testSectionsLoadIndependently();
 await testLongSearchResponseHasNoBrowserDeadline();
 await testTagCountAfterRender();
 await testFailedPageWaitsForManualRetry();
 await testLibraryRefreshPreservesSearchAndCount();
 await testCollectionDownloadStatus();
 await testDownloadFilterUpdatesResultsAndCounts();
 await testPendingDownloadCountDoesNotBlockRefreshOrNavigation();
 await testStoredDownloadTotalsRefreshWithoutCountingOrReloadingThePage();
 console.log('PASS: activity paging and totals, preview handling, independent page/count loading, collection download status, library refresh isolation, cancellation, and manual retry after failure');
})().catch(error=>{console.error(error);process.exitCode=1});
