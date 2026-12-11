"""Export exactly the persisted query snapshot, with an embedded Korean font."""
from io import BytesIO
import os
import threading
from pathlib import Path
from xml.sax.saxutils import escape
from datetime import datetime,timedelta
from collections import defaultdict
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
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
    from reportlab.graphics.shapes import Drawing, String, Rect
    from reportlab.graphics.charts.barcharts import VerticalBarChart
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
    heading = ParagraphStyle('heading', parent=style, fontSize=13, leading=19, spaceAfter=10, keepWithNext=True)
    def p(s): return Paragraph(escape(str(s)).replace('\n','<br/>'), style)
    kst=lambda value:(datetime.fromisoformat(value.replace('Z','+00:00'))+timedelta(hours=9)).strftime('%Y-%m-%d %H:%M:%S')
    story = [Paragraph('MOBOT 공정 실적 보고서', title),
             p('환경: '+('SIMULATION · 모의/시험 기록 (운영 실적 아님)' if report['environment']=='SIMULATION' else 'HARDWARE · 업무 DB 기록 기준')),
             p('조회 기간(KST): '+kst(report['from_utc'])+' ~ '+kst(report['to_utc'])+' (종료 제외)'),
             p('표시 시간대: Asia/Seoul · 정책: '+report['policy_version']),
             p('조회 생성 시각(KST): '+kst(report['generated_at'])),p('조회 ID: '+report['report_id']),Spacer(1,14)]
    def grid(rows, widths):
        t = Table([[p(v) for v in row] for row in rows], colWidths=widths, repeatRows=1, hAlign='LEFT')
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#dcecf4')),
            ('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#f5f7fa')]),
            ('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6)]))
        story.extend([t,Spacer(1,14)])
    grid([['실적 항목','수량','단위']]+[[m['label'],m['value'],m['unit']] for m in report['metrics']],[310,90,100])
    activity = report.get('daily_activity')
    if activity:
        story.extend([PageBreak(), Paragraph('날짜별 실적 추이', heading),
                      p('접수 주문(건) · 조립 동작 완료(회차) · 오류·불합격 기록(건). 각 발생 시각의 한국시간 기준입니다.')])
        # Long ranges use monthly totals instead of hundreds of unreadable date labels.
        monthly = len(activity) > 62
        points = activity
        if monthly:
            grouped = defaultdict(lambda: dict(orders_received=0, assembly_completed=0, error_events=0))
            for row in activity:
                for key in grouped[row['date'][:7]]:
                    grouped[row['date'][:7]][key] += row[key]
            points = [dict(date=key, **values) for key, values in sorted(grouped.items())]
            story.append(p('63일 이상 조회 구간은 월별 합계로 표시합니다. 첫 달·마지막 달은 조회 기간에 포함된 날짜만 집계합니다.'))
        palette = ['#246BCE', '#21936B', '#C14D42']
        series = [('orders_received','접수 주문(건)'), ('assembly_completed','조립 완료(회차)'), ('error_events','오류·불합격(건)')]
        for offset in range(0, len(points), 31):
            rows = points[offset:offset+31]
            drawing = Drawing(500, 230)
            chart = VerticalBarChart()
            chart.x, chart.y, chart.width, chart.height = 38, 40, 454, 154
            chart.data = [[row[key] for row in rows] for key, _ in series]
            chart.categoryAxis.categoryNames = [row['date'] if monthly else row['date'][5:] for row in rows]
            chart.categoryAxis.labels.fontName = 'MobotKorean'
            chart.categoryAxis.labels.fontSize = 7
            chart.categoryAxis.labels.angle = 45
            chart.categoryAxis.labels.boxAnchor = 'ne'
            chart.valueAxis.labels.fontName = 'MobotKorean'
            chart.valueAxis.labels.fontSize = 8
            chart.valueAxis.valueMin = 0
            maximum = max(value for values in chart.data for value in values)
            step = max(1, (maximum+4)//5)
            chart.valueAxis.valueMax = max(step*5, maximum)
            chart.valueAxis.valueStep = step
            chart.valueAxis.visibleGrid = True
            chart.valueAxis.gridStrokeColor = colors.HexColor('#DCE3EB')
            chart.barSpacing = 1
            chart.groupSpacing = 4
            for index, (_, label) in enumerate(series):
                color = colors.HexColor(palette[index])
                chart.bars[index].fillColor = color
                chart.bars[index].strokeColor = None
                drawing.add(Rect(40+index*155, 212, 9, 9, fillColor=color, strokeColor=None))
                drawing.add(String(54+index*155, 213, label, fontName='MobotKorean', fontSize=8))
            drawing.add(chart)
            story.extend([p(rows[0]['date']+' ~ '+rows[-1]['date']), drawing, Spacer(1,8)])
    elif 'daily_activity' not in report:
        story.append(p('이전 조회 스냅샷에는 날짜별 실적 그래프가 없습니다. 새로 조회하면 포함됩니다.'))
    names={3:'3번 서울 HUB',4:'4번 대전 HUB',5:'5번 천안 HUB',6:'6번 오류1',7:'7번 오류2'}
    grid([['허브 / 하역 목적지','완료 회차']]+[[names.get(h['destination'],'목적지 미확인'),h['count']] for h in report['hubs']]
         if report['hubs'] else [['허브 / 하역 목적지','완료 회차'],['하역 기록 없음',0]],[350,150])
    errors={'RECOVERY_REQUIRED':'통신·장치 장애 / 복구 필요','QR_UNREADABLE':'QR 판독 실패','QR_SAVE_FAILED':'QR 배정 저장 실패',
            'INSPECTION_PART_MISSING':'부품 누락 판정','INSPECTION_MISMATCH':'오장착·불일치 판정',
            'INSPECTION_INDETERMINATE':'검사 판정 보류','INSPECTION_UNKNOWN':'검사 판정 보류'}
    grid([['오류·검사 분류','발생 기록 수']]+[[errors.get(e['kind'],e['kind']),e['count']] for e in report['errors']]
         if report['errors'] else [['오류·검사 분류','발생 기록 수'],['기록 없음',0]],[350,150])
    if 'error_history' in report:
        history = report['error_history']
        total = report.get('error_history_total',len(history))
        story.extend([PageBreak(), Paragraph('오류 상세 이력', heading),
                      p(f'기간 내 전체 {total}건 중 최신 {len(history)}건 · 최신 발생 순 · 시간은 KST')])
        if total > len(history):
            story.append(p(f'상세 표시에서 {total-len(history)}건을 생략했습니다. 조회 기간을 줄이면 해당 구간을 자세히 확인할 수 있습니다.'))
        detail_rows = [['발생 시각 / 주문','오류 내용 / 추적 정보']]
        for row in history:
            # Log messages can contain many line breaks within 400 characters.
            # Normalize their whitespace so a single table row stays page-sized;
            # keep the intentional metadata line breaks inserted below.
            compact = lambda value: ' '.join(str(value).split())
            tags = [errors.get(row['kind'],row['kind']), compact(row['message']), '단계: '+compact(row['stage'])]
            if row.get('device_id'): tags.append('장치: '+compact(row['device_id']))
            if row.get('error_code'): tags.append('오류 코드: '+compact(row['error_code']))
            if row.get('cycle_id'): tags.append('회차: '+row['cycle_id'])
            if row.get('command_id'): tags.append('명령: '+row['command_id'])
            tags.append('기록: '+row['record_id'])
            detail_rows.append([kst(row['recorded_at'])+'\n주문 #'+str(row['order_number']), '\n'.join(tags)])
        grid(detail_rows if history else [detail_rows[0],['-','조회 기간에 오류·불합격 기록이 없습니다.']],[128,372])
    else:
        story.append(p('이전 조회 스냅샷에는 오류 상세 이력이 없습니다. 새로 조회하면 포함됩니다.'))
    grid([['한국시간 접수일','접수 주문']]+[[d['date'],d['count']] for d in report['daily_orders']]
         if report['daily_orders'] else [['한국시간 접수일','접수 주문'],['접수 기록 없음',0]],[350,150])
    story.extend(p(note) for note in report['notes'])
    output = BytesIO()
    def footer(c, doc):
        c.setFont('MobotKorean',8);c.drawRightString(550,25,str(doc.page))
    SimpleDocTemplate(output, title='MOBOT 공정 실적 보고서', author='MOBOT',
        leftMargin=42,rightMargin=42,topMargin=40,bottomMargin=40).build(story,onFirstPage=footer,onLaterPages=footer)
    return output.getvalue()
