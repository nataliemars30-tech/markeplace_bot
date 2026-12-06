"""HTML-виджет смены цены (Telegram Bot API 10.4, переоткрыт 06.12).

Ограничения платформы: без полей ввода (только кнопки), HTML ≤32 КБ
(≤4 КБ после zlib-9), состояние chat_data ≤1 КБ, запрос к боту 1–64 байта.
Цены по площадкам виджет считает сам в JS; бот хранит статью/базу у себя.
"""

# Состояние chat_data: {"b": базовая, "m": множитель Флаувау (1.4/1.5),
#                       "t": "Название (АРТ)", "done": "итог", "cancelled": true}
PRICE_WIDGET_HTML = """<style>
.b{font-size:2em;font-weight:700;line-height:1.15}
.g{display:flex;gap:6px;margin:8px 0 4px}
.g button{flex:1;margin:0}
.p{font-size:.87em;color:var(--tg-theme-hint-color)}
button{display:block;width:100%;margin:4px 0}
</style>
<div class="p" id="t"></div>
<div>Базовая: <span class="b" id="b">0</span> ₽</div>
<div class="p" id="pr"></div>
<div class="g">
<button data-d="-500">−500</button><button data-d="-100">−100</button>
<button data-d="100">+100</button><button data-d="500">+500</button>
</div>
<button id="ok">✅ Применить на всех площадках</button>
<button id="no">Отмена</button>
<div class="p" id="s">&nbsp;</div>
<script>
const W=window.TelegramWidget,$=i=>document.getElementById(i);
const r=x=>Math.round(x/10)*10;
function hide(){['ok','no'].forEach(i=>$(i).style.display='none');
document.querySelectorAll('.g button').forEach(x=>x.style.display='none');}
function draw(st){
 if(!st)st={};
 const b=st.b||0,m=st.m||1.5;
 $('b').textContent=b;
 $('pr').textContent='Флаувау '+r((b+150)*m)+' ₽ · Маркет '+r(b*1.5)+' ₽ · Тильда '+r(b*1.1)+' ₽ · Еда '+r(b*1.3)+' ₽';
 if(st.t)$('t').textContent=st.t;
 if(st.done){$('s').textContent=st.done;hide();}
 if(st.cancelled){$('s').textContent='Отменено';hide();}
}
function say(x){$('s').textContent=x||'\\u00a0'}
function req(d){if(!W){say('нет связи');return;}say('…');
 W.request(d).then(a=>{say('');if(a&&a.result){try{draw(JSON.parse(a.result))}catch(e){}}},
 e=>say('Ошибка: '+e.code));}
document.querySelectorAll('.g button').forEach(x=>x.addEventListener('click',()=>req('d:'+x.dataset.d)));
$('ok').addEventListener('click',()=>req('apply'));
$('no').addEventListener('click',()=>req('cancel'));
if(W){W.onEvent('chatDataChanged',()=>{try{draw(JSON.parse(W.chatData||'{}'))}catch(e){}});
try{draw(JSON.parse(W.chatData||'{}'))}catch(e){}}
</script>"""


def widget_state(base: int, mult: float, title: str, **extra) -> dict:
    """chat_data виджета (≤1 КБ)."""
    st = {"b": int(base), "m": mult, "t": title[:80]}
    st.update(extra)
    return st
