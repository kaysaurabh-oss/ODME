"""Offline, synthetic fixtures. No external connection or live trading mutation."""
import ast
import json
import unittest
from pathlib import Path
from datetime import datetime, timezone, timedelta
import superbrain_journey_policy as j
import superbrain_gpt_handoff as h

NOW=1796562000000
TF=15
STEP=TF*60_000

def fp(i,side,low,high,event='',age=0,status='ACTIVE',strength='STRONG',**kw):
    return dict(zone_id=i,side=side,low=low,high=high,tf=TF,status=status,event_type=event,event_time=NOW-age*STEP if event else None,bars_since_event=age if event else None,strength=strength,valid=True,**kw)

def context(of='STRONG_BULLISH',px=105,**kw):
    c=dict(price=px,exec_tf=str(TF),row=dict(bar_time=NOW,exec_of=of),book_available=True,raw=dict(exec_atr=5,battlefield_range_position_pct=35),
       defender=dict(role='DEFENDER',side='DEMAND',state='ACTIVE',low=89,high=95,distal=89,proximal=95,tf=60),
       challenger=dict(role='CHALLENGER',side='SUPPLY',state='ACTIVE',low=135,high=140,distal=140,proximal=135,tf=60),
       hurdles=[fp('d1','DEMAND',97,101,'DEFENCE_CONFIRMED',age=2),fp('s1','SUPPLY',120,123)])
    c.update(kw);return c

def tape(*prices):
    return [dict(bar_ms=NOW-(len(prices)-i)*STEP,close=px,tf=TF,battlefield_pct=35) for i,px in enumerate(prices)]

BULL=dict(direction='BULLISH',expansion_direction='UPSIDE',expansion_risk='HIGH')
BEAR=dict(direction='BEARISH',expansion_direction='DOWNSIDE',expansion_risk='HIGH')
NEUTRAL=dict(direction='NEUTRAL',expansion_direction='NONE',expansion_risk='LOW')

class ForecastTests(unittest.TestCase):
    def test_bullish_high_and_structural_entry(self):
        x=j.forecast(context(),'BULLISH',BULL,tape(99,102),healthy=True,option_enabled=True)
        self.assertEqual(x['primary']['direction'],'LONG');self.assertEqual(x['primary']['conviction'],'HIGH')
        self.assertEqual(x['primary']['destination']['zone_id'],'s1');self.assertEqual(x['alternate']['destination']['zone_id'],'d1')
        self.assertTrue(x['action'].startswith('BUILD LONG'));self.assertEqual(x['scalp'],'LONG')
    def test_bearish_challenger_priority(self):
        c=context(of='STRONG_BEARISH',px=112,hurdles=[fp('d1','DEMAND',85,90),fp('s1','SUPPLY',115,119,'DEFENCE_CONFIRMED',age=2)])
        x=j.forecast(c,'BEARISH',BEAR,tape(118,115),healthy=True,option_enabled=True)
        self.assertEqual(x['support']['role'],'CHALLENGER');self.assertEqual(x['primary']['direction'],'SHORT');self.assertTrue(x['action'].startswith('BUILD SHORT'))
    def test_adverse_route_no_countertrend_structural_entry(self):
        c=context(of='STRONG_BEARISH',px=110,hurdles=[fp('s1','SUPPLY',115,119,'DEFENCE_CONFIRMED',age=2),fp('d1','DEMAND',90,95)])
        x=j.forecast(c,'BULLISH',BEAR,tape(116,113),healthy=True,option_enabled=True)
        self.assertEqual(x['primary']['direction'],'SHORT');self.assertEqual(x['action'],'WAIT');self.assertEqual(x['scalp'],'SHORT')
    def test_edge_only_scalp(self):
        x=j.forecast(context(),'BULLISH',{},tape(99,102),healthy=True,option_enabled=False)
        self.assertEqual(x['primary']['conviction'],'HIGH');self.assertEqual(x['scalp'],'LONG')
    def test_options_missing_odme_no_scalp(self):
        x=j.forecast(context(),'BULLISH',{},tape(99,102),healthy=True,option_enabled=True)
        self.assertIsNone(x['scalp'])
    def test_low_expansion_no_scalp(self):
        x=j.forecast(context(),'BULLISH',dict(direction='BULLISH',expansion_risk='WATCH',expansion_direction='UPSIDE'),tape(99,102),healthy=True,option_enabled=True)
        self.assertIsNone(x['scalp'])
    def test_unhealthy_no_new_action(self):
        x=j.forecast(context(),'BULLISH',BULL,tape(99,102),healthy=False,option_enabled=True)
        self.assertEqual(x['action'],'WAIT');self.assertIsNone(x['scalp']);self.assertEqual(x['primary']['conviction'],'LOW')
    def test_no_trend_no_action(self):
        x=j.forecast(context(),None,BULL,tape(99,102),healthy=True,option_enabled=True)
        self.assertEqual(x['action'],'WAIT');self.assertIsNone(x['scalp'])
    def test_sideways_defender(self):
        x=j.forecast(context(),'SIDEWAYS',NEUTRAL,tape(99,102),healthy=True,option_enabled=True)
        self.assertEqual(x['preferred'],'LONG');self.assertEqual(x['support']['role'],'DEFENDER')
    def test_missing_destination(self):
        c=context(hurdles=[fp('d1','DEMAND',97,101,'DEFENCE_CONFIRMED',age=2)])
        x=j.forecast(c,'BULLISH',BULL,tape(99,102),healthy=True,option_enabled=True)
        self.assertIsNone(x['alternate']['destination']);self.assertEqual(x['action'],'WAIT')
    def test_broken_support_no_build(self):
        c=context(of='STRONG_BEARISH',px=95,hurdles=[fp('d1','DEMAND',97,101,'RUN_CONFIRMED',age=2,status='RUN'),fp('d2','DEMAND',80,85),fp('s1','SUPPLY',120,123)])
        x=j.forecast(c,'BULLISH',BEAR,tape(104,100),healthy=True,option_enabled=True)
        self.assertEqual(x['primary']['destination']['zone_id'],'d2');self.assertEqual(x['action'],'WAIT')
    def test_no_chase(self):
        x=j.forecast(context(px=111),'BULLISH',BULL,tape(101,105),healthy=True,option_enabled=True)
        self.assertEqual(x['action'],'WAIT')
    def test_no_price(self):
        x=j.forecast(context(px=None),'BULLISH',BULL,[],healthy=False,option_enabled=True)
        self.assertEqual(x['action'],'WAIT')

class HedgeTests(unittest.TestCase):
    def setUp(self):
        self.ladder=dict(price=100,level_rank_reliable=True,
            above=[dict(far=105,sources=['FP']),dict(far=110,sources=['CE_WALL'])],
            below=[dict(far=95,sources=['FP']),dict(far=90,sources=['PE_WALL'])],
            raw_levels=[dict(low=104,high=105,semantic_side='SUPPLY',sources=['FP']),dict(low=95,high=96,semantic_side='DEMAND',sources=['FP'])])
        self.quote=lambda opt,k:dict(premium=2,bid=1.9,ask=2.1,strike=k,contract_type=opt)
        self.strikes=[80,85,90,95,100,105,110,115,120,125]
    def test_two_votes_l1(self):
        c=j.hedge_candidate('CE',102,'BEARISH',BEAR,self.ladder,self.strikes,self.quote)
        self.assertEqual((c['status'],c['rank'],c['strike']),('CANDIDATE',1,110))
    def test_one_vote_l2(self):
        c=j.hedge_candidate('CE',102,'BEARISH',NEUTRAL,self.ladder,self.strikes,self.quote)
        self.assertEqual((c['status'],c['rank'],c['strike']),('CANDIDATE',2,115))
    def test_zero_votes_wait(self):
        self.assertEqual(j.hedge_candidate('CE',102,'BULLISH',NEUTRAL,self.ladder,self.strikes,self.quote)['status'],'WAIT')
    def test_adverse_upside_veto(self):
        self.assertEqual(j.hedge_candidate('CE',102,'BEARISH',BULL,self.ladder,self.strikes,self.quote)['status'],'AVOID')
    def test_adverse_downside_veto(self):
        self.assertEqual(j.hedge_candidate('PE',98,'BULLISH',BEAR,self.ladder,self.strikes,self.quote)['status'],'AVOID')
    def test_ce_not_itm_avg(self):
        c=j.hedge_candidate('CE',118,'BEARISH',BEAR,self.ladder,self.strikes,self.quote)
        self.assertEqual(c['strike'],120)
    def test_pe_not_itm_avg(self):
        c=j.hedge_candidate('PE',87,'BULLISH',BULL,self.ladder,self.strikes,self.quote)
        self.assertEqual(c['strike'],85)
    def test_missing_average(self):
        self.assertEqual(j.hedge_candidate('CE',None,'BEARISH',BEAR,self.ladder,self.strikes,self.quote)['status'],'WAIT')
    def test_unreliable_map(self):
        self.ladder['level_rank_reliable']=False
        self.assertEqual(j.hedge_candidate('CE',100,'BEARISH',BEAR,self.ladder,self.strikes,self.quote)['status'],'WAIT')
    def test_no_actual_quote(self):
        self.assertEqual(j.hedge_candidate('CE',100,'BEARISH',BEAR,self.ladder,self.strikes,lambda *a:{} )['status'],'WAIT')
    def test_no_structural_barrier(self):
        self.ladder['above']=[dict(far=105,sources=['CE_WALL']),dict(far=110,sources=['POC'])];self.ladder['raw_levels']=[]
        self.assertEqual(j.hedge_candidate('CE',100,'BEARISH',BEAR,self.ladder,self.strikes,self.quote)['status'],'WAIT')
    def test_unknown_expansion(self):
        self.assertEqual(j.hedge_candidate('CE',100,'BEARISH',{},self.ladder,self.strikes,self.quote)['status'],'WAIT')

class LedgerTests(unittest.TestCase):
    def row(self,i,effect,side,qty,price,cat='STRUCTURAL',leg='a',campaign='p',fee=0,**kw):
        d=dict(event_id=str(i),executed_at=f'2026-12-06T00:{i:02d}:00+00:00',instrument='TEST',campaign_id=campaign,leg_id=leg,category=cat,contract_type='FUT',contract_id='TEST-FUT',expiry='DEC',side=side,effect=effect,quantity=qty,quantity_unit='LOT',multiplier=10,fill_price=price,currency='INR',fees=fee)
        d.update(kw);return [d.get(k,'') for k in j.HEADERS]
    def test_weighted_average_and_realized(self):
        x=j.ledger_summary([j.HEADERS,self.row(1,'OPEN','BUY',1,100,fee=2),self.row(2,'ADD','BUY',1,110,fee=2),self.row(3,'REDUCE','SELL',1,115,fee=2)],'TEST')
        self.assertTrue(x['ok']);l=x['legs'][0];self.assertEqual((l['quantity'],l['average'],l['gross'],l['net']),(1,105,100,94))
    def test_short_profit(self):
        x=j.ledger_summary([j.HEADERS,self.row(1,'OPEN','SELL',1,100),self.row(2,'CLOSE','BUY',1,90)],'TEST')
        self.assertTrue(x['ok']);self.assertEqual(x['legs'][0]['gross'],100);self.assertEqual(x['legs'][0]['quantity'],0)
    def test_hedge_and_scalp_separate(self):
        opt=dict(contract_type='CE',contract_id='TEST-CE',strike=110)
        vals=[j.HEADERS,self.row(1,'OPEN','BUY',1,100),self.row(2,'OPEN','SELL',1,5,cat='HEDGE',leg='b',**opt),self.row(3,'CLOSE','BUY',1,2,cat='HEDGE',leg='b',**opt),self.row(4,'OPEN','BUY',1,90,cat='SCALP',leg='c',campaign='q'),self.row(5,'CLOSE','SELL',1,95,cat='SCALP',leg='c',campaign='q')]
        x=j.ledger_summary(vals,'TEST');self.assertTrue(x['ok']);self.assertEqual({r['category']:r['gross'] for r in x['totals']},{'STRUCTURAL':0,'HEDGE':30,'SCALP':50})
    def test_missing_fees_not_invented(self):
        x=j.ledger_summary([j.HEADERS,self.row(1,'OPEN','BUY',1,100,fee='')],'TEST');self.assertIsNone(x['legs'][0]['net'])
    def test_duplicate_fails(self):
        r=self.row(1,'OPEN','BUY',1,100);self.assertFalse(j.ledger_summary([j.HEADERS,r,r],'TEST')['ok'])
    def test_close_too_many_fails(self):
        self.assertFalse(j.ledger_summary([j.HEADERS,self.row(1,'OPEN','BUY',1,100),self.row(2,'CLOSE','SELL',2,105)],'TEST')['ok'])
    def test_no_hypothetical_data(self):
        self.assertEqual(j.ledger_summary([j.HEADERS],'TEST')['legs'],[])

class HandoffTests(unittest.TestCase):
    def make(self,options=False):
        now=datetime.now(timezone.utc).isoformat();p=dict(instrument='TEST',_gpt_scan_id='test',_gpt_completed_at=now,mapping=dict(odme_scan_enabled=options,selected_expiry='DEC' if options else ''))
        ctx=dict(trend='BULLISH',trend_tf='15',trend_observed_at=now,effective_rulebook_version=j.VERSION,core_compatibility_version=j.CORE_VERSION,session=dict(is_open=True),market_scan_id='market')
        kwargs=dict(rulebook_version=j.VERSION,edge=dict(exec_tf='15'),edge_live=True,odme_summary={},assessment={},level_map={},entries=[],campaigns={},context=ctx,strikes=[110] if options else [])
        return p,kwargs
    def test_edge_ready_prompt_news_odme(self):
        p,kw=self.make();r=h.build_row(p,**kw);self.assertEqual(r[9],'READY');self.assertEqual(r[7],'FALSE');q=h.prompt_for(r);self.assertIn('Why This View / Event Risk / Next Action Recommendation',q);self.assertNotIn('Why This View / ODME',q);self.assertIn('No separate GPT ODME or campaign management heading',q);self.assertIn('BULLISH',q)
    def test_wrong_tf_blocked(self):
        p,kw=self.make();kw['context']['trend_tf']='3';self.assertRaises(ValueError,h.build_row,p,**kw)
    def test_wrong_version_blocked(self):
        p,kw=self.make();kw['rulebook_version']='OLD';self.assertRaises(ValueError,h.build_row,p,**kw)
    def test_incomplete_odme_review(self):
        p,kw=self.make(True);p['odme_live']=True;p['odme_outcome']={'meta':{'expiry':'DEC','instrument':'TEST','ts':p['_gpt_completed_at'],'notes':'unfetched=2'},'usable':15,'contracts':20,'future_ltp':100,'result':{}};r=h.build_row(p,**kw);self.assertEqual(r[9],'REVIEW_ONLY');self.assertFalse(json.loads(r[12])['verified'])
    def test_verified_odme_ready(self):
        p,kw=self.make(True);p['odme_live']=True;p['odme_outcome']={'meta':{'expiry':'DEC','instrument':'TEST','ts':p['_gpt_completed_at'],'notes':'unfetched=0'},'usable':15,'contracts':20,'future_ltp':100,'result':{}};self.assertEqual(h.build_row(p,**kw)[9],'READY')
    def test_receipt_expiration(self):
        now=datetime.now(timezone.utc);self.assertFalse(h.recent_receipt((now-timedelta(minutes=6)).isoformat(),now=now))
    def test_screen_section_order_and_no_renko_input(self):
        text=Path(__file__).with_name('app.py').read_text();tree=ast.parse(text);funcs={n.name:ast.get_source_segment(text,n) for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in {'_sb_render_journey_terminal','_sj_render_trend','render_public_superbrain'}};screen=funcs['_sb_render_journey_terminal'];self.assertLess(screen.index('### Journey'),screen.index('_sj_render_odme_section'));self.assertLess(screen.index('_sj_render_odme_section'),screen.index('### Campaign Management'));trend=funcs['_sj_render_trend'];self.assertIn('st.selectbox',trend);self.assertNotIn('st.button',trend);self.assertNotIn('st.number_input',trend);self.assertNotIn('_sb_render_trade_confirmation',funcs['render_public_superbrain'])

if __name__=='__main__':unittest.main(verbosity=2)
