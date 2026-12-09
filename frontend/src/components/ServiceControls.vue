<script setup lang="ts">
import {onMounted, onUnmounted, ref} from 'vue'
import {Power, LoaderCircle} from 'lucide-vue-next'
import {api, notify} from '../lib'
type Control = {business:string;label:string;enabled:boolean;stopping:boolean;active:number}
const items=ref<Control[]>([]), busy=ref(''), error=ref(''), selected=ref<Control|null>(null)
const order=['registration','subscription','refund']
async function load(){
 try { const result=await api('/admin/service-controls'); items.value=result.items.sort((a:Control,b:Control)=>order.indexOf(a.business)-order.indexOf(b.business)) }
 catch(e){error.value=(e as Error).message}
}
async function apply(item:Control,enabled:boolean){
 busy.value=item.business;error.value=''
 try {
  const result=await api('/admin/service-controls/'+item.business,'PUT',{enabled})
  selected.value=null
  notify(enabled?item.label+'业务已开启':`${item.label}已关闭，结束 ${result.ended} 笔，释放 ${(result.released/100).toFixed(2)} 积分`)
 }catch(e){error.value=(e as Error).message}
 finally{busy.value='';await load()}
}
let timer:ReturnType<typeof setInterval>|undefined
onMounted(()=>{void load();timer=setInterval(()=>{if(items.value.some(item=>item.stopping)&&!busy.value)void load()},2000)})
onUnmounted(()=>{if(timer)clearInterval(timer)})
</script>
<template>
 <section class="service-controls" aria-labelledby="service-control-title">
  <h3 id="service-control-title">业务总开关</h3>
  <p class="muted small">关闭后停止网页、API 及后台提交，结束排队和执行中的订单，释放未结算的冻结积分。已发往上游的请求可能仍会完成，请在原订单核实结果。</p>
  <p v-if="error" class="alert danger" role="alert">{{error}}</p>
  <div class="service-rows">
   <div v-for="item in items" :key="item.business" class="service-row">
    <div><strong>{{item.label}}办理</strong><span class="service-state" :class="{open:item.enabled}">{{item.stopping?'正在结束订单':item.enabled?'已开启':'已关闭'}}</span><small>{{item.active}} 笔未结束</small></div>
    <button class="btn" :class="item.enabled?'secondary':'primary'" :disabled="!!busy||item.stopping" @click="item.enabled?selected=item:apply(item,true)"><LoaderCircle v-if="busy===item.business" :size="16" class="spinning"/><Power v-else :size="16"/>{{item.enabled?'关闭业务':'开启业务'}}</button>
   </div>
  </div>
  <div v-if="selected" class="service-confirm" role="alertdialog" aria-modal="false" aria-labelledby="service-confirm-title">
   <strong id="service-confirm-title">关闭{{selected.label}}业务？</strong>
   <p>排队和执行中的订单将结束，未结算的冻结积分会退回。重新开启后，这些订单不会自动重跑。</p>
   <div class="confirm-actions"><button class="btn secondary" :disabled="!!busy" @click="selected=null">返回</button><button class="btn danger" :disabled="!!busy" @click="apply(selected,false)">{{busy?'正在处理…':'关闭并结束订单'}}</button></div>
  </div>
 </section>
</template>
<style scoped>
.service-controls{margin-bottom:28px;padding-bottom:24px;border-bottom:1px solid var(--line)}h3{margin:0 0 8px}.service-controls>p{line-height:1.8;max-width:850px}.service-rows{border:1px solid var(--line);border-radius:12px;overflow:hidden}.service-row{display:flex;justify-content:space-between;align-items:center;gap:16px;padding:16px 18px}.service-row+.service-row{border-top:1px solid var(--line)}.service-row strong{font-size:14px}.service-row small{display:block;color:var(--muted);margin-top:7px}.service-state{margin-left:12px;color:var(--muted);font-size:12px}.service-state.open{color:var(--primary,#0f766e)}.service-confirm{margin-top:14px;padding:18px;border:1px solid #efb6b6;border-radius:10px;background:var(--surface)}.service-confirm p{font-size:13px;line-height:1.8}.confirm-actions{display:flex;justify-content:flex-end;gap:10px}.service-confirm .danger{background:#b42318;color:white}@media(max-width:500px){.service-row{padding:14px}.service-row .btn{font-size:12px;padding:9px 11px}.service-state{margin-left:8px}}
</style>
