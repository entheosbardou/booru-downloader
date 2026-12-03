// Download counts own their requests independently of the results page.
let collectionDownloadCheck=null;

function resetCollectionDownloadStatus(){
 collectionDownloadCheck?.abort();
 collectionDownloadCheck=null;
 const button=$('check-collection-downloads');
 button.classList.toggle('hidden',!activeSearch()?.children);
 button.disabled=false;
 $('collection-download-status').textContent='';
}

async function checkCollectionDownloads(){
 if(!activeSearch()?.children||collectionDownloadCheck)return;
 const controller=collectionDownloadCheck=new AbortController();
 const button=$('check-collection-downloads'),status=$('collection-download-status');
 button.disabled=true;
 status.textContent='Checking collection downloads…';
 try{
  const {total,downloaded,exhausted,checked_files}=await api(`${activePath()}/download-status`,{},{signal:controller.signal,timeout:null});
  if(collectionDownloadCheck!==controller)return;
  Object.assign(activeSearch(),{count:total,downloaded});
  renderSelectedResultTotals();
  const counts=`${downloaded.toLocaleString()} of ${total.toLocaleString()} downloaded`;
  const remaining=total-downloaded;
  let summary;
  if(!total)summary='No saved posts';
  else if(remaining)summary=`${counts} · ${remaining.toLocaleString()} remaining`;
  else summary=exhausted?`Fully downloaded · ${counts}`:`All saved posts downloaded · ${counts}`;
  if(!exhausted)summary+=' · Site searches unfinished';
  const files=`${checked_files.toLocaleString()} file ${checked_files===1?'location':'locations'} checked`;
  status.textContent=`${summary} · ${files}`;
  page=1;
  selected.clear();
  resetDownloadResultCount();
  await loadPosts().catch(error=>toast(error.message,true));
 }catch(error){
  if(collectionDownloadCheck===controller)status.textContent=`Could not check downloads. ${error.message}`;
 }finally{
  if(collectionDownloadCheck===controller){
   collectionDownloadCheck=null;
   button.disabled=false;
  }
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
