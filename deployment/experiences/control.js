// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
// Local-only UI extension. Tokens never leave this tab's memory.
const controller={mine:false,token:'',acting:false,busy:false,
  headers(){return {'X-XR-AI-Control':this.token}},
  render(){let readonly=!this.mine||this.acting||this.busy;for(let id of ['start','stop'])$(id).disabled||=readonly;for(let id of ['load','c','auth','use','ft'])$(id).disabled=readonly;$('control').disabled=!this.mine&&this.locked;$('controlBanner').className='actions control-banner '+(this.mine?'owned':this.locked?'locked':'available');$('controlHeading').textContent=this.mine?'You’re in control':this.locked?'Another session has control':'Take control to make changes'},
  begin(){if(!this.mine||this.acting||this.busy)return false;this.acting=true;this.render();return true},
  end(){this.acting=false}
};
// Extend only our local UI; the shared Brev page has no lease dependency.
const sharedApi=api,sharedRender=render,sharedAct=act,sharedRefresh=refresh;
api=(path,options={})=>sharedApi(path,{...options,headers:{...options.headers,...controller.headers()}});
render=x=>{sharedRender(x);controller.render()};
act=async(...args)=>{if(!controller.begin())return;try{await sharedAct(...args);let m=$('message');if(args[0]==='/api/start'&&m.className==='muted'&&m.textContent==='Done')m.textContent='Deployment requested. Follow the status above.'}finally{controller.end();if(view)render(view)}};
refresh=async()=>{await control();await sharedRefresh()};
async function control(change=false){let s=controller,previous=s.token;try{let x=await api('/api/control'+(change==='release'?'/release':''),change?{method:'POST',headers:{'X-XR-AI-Request':'1'},body:''}:{});if(s.token!==previous)return;s.token=x.mine?(x.token||s.token):'';s.mine=x.mine;s.locked=x.locked;s.busy=!!x.busy;$('lease').textContent=s.busy?'Operation in progress. Releasing control does not cancel it; further changes wait until it finishes.':s.mine?'Choose an experience and deploy, or change the revision below.':x.locked?'You can watch activity. Changes are locked until that session releases control.':'View only · take control before deploying or changing the revision.';$('control').textContent=s.mine?'Release control':'Take control'}catch(e){if(s.token!==previous)return;s.token='';s.mine=false;s.locked=false;$('lease').textContent=e.message}if(view)render(view);s.render()}
$('control').onclick=()=>control(controller.mine?'release':'take');setInterval(()=>{if(controller.token)control('renew')},15000);
