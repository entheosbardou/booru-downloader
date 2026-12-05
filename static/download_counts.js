// Download counts own their requests independently of the results page.
let collectionDownloadCheck=null;
let collectionDownloadTimer;

function resetCollectionDownloadStatus(){
 collectionDownloadCheck?.abort();
 clearTimeout(collectionDownloadTimer);
 const hasCollection=Boolean(activeSearch()?.children);
 collectionDownloadCheck=hasCollection?new AbortController():null;
 const button=$('check-collection-downloads');
 button.classList.toggle('hidden',!hasCollection);
 button.disabled=false;
 $('collection-download-status').textContent='';
 if(hasCollection)refreshCollectionDownloadCheck();
}

function checkCollectionDownloads(){
 if(collectionDownloadCheck&&!$('check-collection-downloads').disabled)
  return refreshCollectionDownloadCheck(true);
}

async function refreshCollectionDownloadCheck(queue=false,wasPending=false){
 const controller=collectionDownloadCheck;
 const button=$('check-collection-downloads'),status=$('collection-download-status');
 button.disabled=true;
 if(queue)status.textContent='Queueing download check…';
 let pending=false;
 try{
  const result=await api(`${activePath()}/download-check`,queue?{}:undefined,{signal:controller.signal});
  if(collectionDownloadCheck!==controller)return;
  if(result.status==='queued'||result.status==='running'){
   pending=true;
   status.textContent=result.status==='queued'?'Download check queued.':'Checking collection downloads…';
   collectionDownloadTimer=setTimeout(()=>refreshCollectionDownloadCheck(false,true),3500);
   return;
  }
  if(result.status==='failed'){
   status.textContent=`Could not check downloads. ${result.error}`;
   return;
  }
  if(result.status!=='done')return;
  const {total,downloaded,exhausted,checked_files}=result;
  const counts=`${downloaded.toLocaleString()} of ${total.toLocaleString()} downloaded`;
  const remaining=total-downloaded;
  let summary;
  if(!total)summary='No saved posts';
  else if(remaining)summary=`${counts} · ${remaining.toLocaleString()} remaining`;
  else summary=exhausted?`Fully downloaded · ${counts}`:`All saved posts downloaded · ${counts}`;
  if(!exhausted)summary+=' · Site searches unfinished';
  const files=`${checked_files.toLocaleString()} file ${checked_files===1?'location':'locations'} checked`;
  status.textContent=`Last check · ${summary} · ${files}`;
  if(wasPending){
   Object.assign(activeSearch(),{count:total,downloaded});
   renderSelectedResultTotals();
   resetDownloadResultCount();
   await loadPosts().catch(error=>toast(error.message,true));
  }
 }catch(error){
  if(collectionDownloadCheck===controller)status.textContent=`Could not load download check status. ${error.message}`;
 }finally{
  if(collectionDownloadCheck===controller)button.disabled=pending;
 }
}

function renderSelectedResultTotals(){
 const found=activeSearch(),status=$('count');
 if(!found){status.textContent='';return}
 const counts=[`${found.count.toLocaleString()} saved`];
 if(Number.isInteger(found.downloaded)){
  counts.push(`${found.downloaded.toLocaleString()} downloaded`,
              `${(found.count-found.downloaded).toLocaleString()} remaining`);
 }
 status.textContent=counts.join(' · ');
}

function downloadResultCountLabel(total,totalPages){
 return `${total.toLocaleString()} matching results · ${totalPages.toLocaleString()} pages`;
}

function showStoredDownloadResultCount(){
 const found=activeSearch(),downloadState=downloadFilter();
 if(!found||downloadState==='all'||$('filter').value.trim())return;
 const total=downloadState==='downloaded'?found.downloaded:found.count-found.downloaded;
 $('browse-total').textContent=downloadResultCountLabel(total,Math.max(1,Math.ceil(total/perPage)));
}

let downloadResultCount=null;

function resetDownloadResultCount(){
 downloadResultCount?.controller.abort();
 downloadResultCount=null;
}

function prepareDownloadResultCount(key){
 if(downloadResultCount?.key!==key)resetDownloadResultCount();
}

function invalidateDownloadResultCount(){
 // Reuse a matching request already in flight. A later visit can refresh its snapshot.
 if(!downloadResultCount?.pending)resetDownloadResultCount();
}

function showDownloadResultCount({base,query,key}){
 if(!downloadResultCount){
  const count=downloadResultCount={
   key,controller:new AbortController(),pending:true,message:'Counting matching results…'
  };
  api(`${base}/count?${query}`,undefined,{signal:count.controller.signal,timeout:40000})
   .then(({total,total_pages})=>{
    count.message=downloadResultCountLabel(total,total_pages);
   }).catch(()=>{
    count.message='Count unavailable. Use Go to retry.';
   }).finally(()=>{
    count.pending=false;
    if(downloadResultCount===count)$('browse-total').textContent=count.message;
   });
 }
 $('browse-total').textContent=downloadResultCount.message;
}
