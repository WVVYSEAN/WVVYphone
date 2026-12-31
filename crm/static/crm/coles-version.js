window.coleRequest = async (url, body, method='POST') => {
  const csrf = document.cookie.split('; ').find(c=>c.startsWith('csrftoken='))?.split('=')[1] || '';
  const response = await fetch(url,{method,headers:{'Content-Type':'application/json','X-CSRFToken':decodeURIComponent(csrf)},body:JSON.stringify(body)});
  let data; try { data=await response.json(); } catch { throw new Error('The server could not complete this action. Please try again.'); }
  if (!response.ok || data.error || data.ok === false) throw new Error(data.error || 'Could not complete this action.');
  return data;
};
document.addEventListener('click',event=>{
  document.querySelectorAll('.cole-account[open]').forEach(menu=>{if(!menu.contains(event.target))menu.open=false;});
});
document.addEventListener('keydown',event=>{if(event.key==='Escape')document.querySelectorAll('.cole-account[open]').forEach(menu=>menu.open=false);});
