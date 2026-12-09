"""Export exactly the persisted query snapshot, with an embedded Korean font."""
from io import BytesIO
import os
import threading
from pathlib import Path
from xml.sax.saxutils import escape
from datetime import datetime,timedelta
from .common import Fault


_pdf_lock=threading.Lock()


def render(report):
    with _pdf_lock:
        return _render(report)


def _render(report):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    candidates = [os.environ.get('MOBOT_PDF_FONT', ''), str(Path(os.environ.get('WINDIR','C:/Windows'))/'Fonts/malgun.ttf'),
                  '/usr/share/fonts/truetype/nanum/NanumGothic.ttf']
    font = next((p for p in candidates if p and Path(p).is_file()), None)
    if not font:
        raise Fault(503, 'DEVICE_UNAVAILABLE', '한글 PDF 글꼴이 없습니다. MOBOT_PDF_FONT를 설정하세요.', 'OPERATOR')
    try:
        if 'MobotKorean' not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont('MobotKorean', font))
    except Exception as error:
        raise Fault(503, 'DEVICE_UNAVAILABLE', '한글 PDF 글꼴을 읽을 수 없습니다.', 'OPERATOR') from error
    style = ParagraphStyle('body', fontName='MobotKorean', fontSize=9, leading=14, wordWrap='CJK')
    title = ParagraphStyle('title', parent=style, fontSize=18, leading=25, spaceAfter=14)
    def p(s): return Paragraph(escape(str(s)), style)
    kst=lambda value:(datetime.fromisoformat(value.replace('Z','+00:00'))+timedelta(hours=9)).strftime('%Y-%m-%d %H:%M:%S')
    story = [Paragraph('MOBOT 공정 실적 보고서', title),
             p('환경: '+('SIMULATION · 모의/시험 기록 (운영 실적 아님)' if report['environment']=='SIMULATION' else 'HARDWARE · 업무 DB 기록 기준')),
             p('조회 기간(KST): '+kst(report['from_utc'])+' ~ '+kst(report['to_utc'])+' (종료 제외)'),
             p('표시 시간대: Asia/Seoul · 정책: '+report['policy_version']),
             p('조회 생성 시각: '+report['generated_at']),p('조회 ID: '+report['report_id']),Spacer(1,14)]
    def grid(rows, widths):
        t = Table([[p(v) for v in row] for row in rows], colWidths=widths, repeatRows=1, hAlign='LEFT')
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#dcecf4')),
            ('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#f5f7fa')]),
            ('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6)]))
        story.extend([t,Spacer(1,14)])
    grid([['실적 항목','수량','단위']]+[[m['label'],m['value'],m['unit']] for m in report['metrics']],[310,90,100])
    names={3:'3번 서울 HUB',4:'4번 대전 HUB',5:'5번 천안 HUB',6:'6번 오류1',7:'7번 오류2'}
    grid([['허브 / 하역 목적지','완료 회차']]+[[names.get(h['destination'],'목적지 미확인'),h['count']] for h in report['hubs']]
         if report['hubs'] else [['허브 / 하역 목적지','완료 회차'],['하역 기록 없음',0]],[350,150])
    errors={'RECOVERY_REQUIRED':'통신·장치 장애 / 복구 필요','QR_UNREADABLE':'QR 판독 실패','QR_SAVE_FAILED':'QR 배정 저장 실패',
            'INSPECTION_PART_MISSING':'부품 누락 판정','INSPECTION_MISMATCH':'오장착·불일치 판정',
            'INSPECTION_INDETERMINATE':'검사 판정 보류','INSPECTION_UNKNOWN':'검사 판정 보류'}
    grid([['오류·검사 분류','발생 기록 수']]+[[errors.get(e['kind'],e['kind']),e['count']] for e in report['errors']]
         if report['errors'] else [['오류·검사 분류','발생 기록 수'],['기록 없음',0]],[350,150])
    grid([['한국시간 접수일','접수 주문']]+[[d['date'],d['count']] for d in report['daily_orders']]
         if report['daily_orders'] else [['한국시간 접수일','접수 주문'],['접수 기록 없음',0]],[350,150])
    story.extend(p(note) for note in report['notes'])
    output = BytesIO()
    def footer(c, doc):
        c.setFont('MobotKorean',8);c.drawRightString(550,25,str(doc.page))
    SimpleDocTemplate(output, title='MOBOT 공정 실적 보고서', author='MOBOT',
        leftMargin=42,rightMargin=42,topMargin=40,bottomMargin=40).build(story,onFirstPage=footer,onLaterPages=footer)
    return output.getvalue()
