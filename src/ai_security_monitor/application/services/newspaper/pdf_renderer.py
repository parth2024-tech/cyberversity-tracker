"""
ReportLab PDF Broadsheet Renderer for The Global AI Gazette.
Extracted from NewspaperRenderer to separate HTML/Markdown editorial rendering
from 10-page PDF canvas & platypus flowable compilation.
"""

from __future__ import annotations

import gc
import html
from datetime import datetime
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    HRFlowable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from ai_security_monitor.domain.entities import Entry


class NumberedCanvas(canvas.Canvas):
    """Two-pass canvas for total page count, running headers, and security imprimaturs."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):  # noqa: N802 (ReportLab Canvas override)
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_decorations(num_pages)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)
        self._saved_page_states.clear()

    def draw_page_decorations(self, page_count):
        self.saveState()
        self.setFont("Helvetica-Bold", 7)
        self.setFillColor(colors.HexColor("#475569"))

        # Running Header on pages > 1
        if self._pageNumber > 1:
            self.drawString(
                36,
                756,
                "THE GLOBAL AI GAZETTE — WORLDWIDE AI ECOSYSTEM • 10-PAGE INTELLIGENCE DOSSIER",
            )
            self.drawRightString(576, 756, f"PAGE {self._pageNumber} OF {page_count}")
            self.setStrokeColor(colors.HexColor("#94a3b8"))
            self.setLineWidth(0.75)
            self.line(36, 750, 576, 750)

        # Running Footer on all pages
        self.setStrokeColor(colors.HexColor("#94a3b8"))
        self.setLineWidth(0.75)
        self.line(36, 32, 576, 32)
        self.setFont("Helvetica", 7)
        self.drawString(
            36,
            22,
            "THE GLOBAL AI GAZETTE • WORLDWIDE AI ECOSYSTEM INTELLIGENCE • ALL RIGHTS RESERVED",
        )
        self.drawRightString(576, 22, f"PAGE {self._pageNumber} OF {page_count}")
        self.restoreState()


class NewspaperPdfRenderer:
    """Renders 10-page ReportLab PDF broadsheet dossiers using editorial helpers."""

    def render_pdf(
        self,
        editorial: Any,
        pdf_path: Path,
        entries: list[Entry],
        categorized: dict[str, Any],
        edition_num: int,
        generated_at: datetime,
        window_hours: int,
    ) -> None:
        """Render an authoritative 10-page executive intelligence PDF broadsheet dossier."""
        doc = SimpleDocTemplate(
            str(pdf_path),
            pagesize=letter,
            leftMargin=36,
            rightMargin=36,
            topMargin=38,
            bottomMargin=40,
        )

        masthead_title = ParagraphStyle(
            "MastheadTitle",
            fontName="Helvetica-Bold",
            fontSize=21,
            leading=24,
            alignment=1,
            textColor=colors.HexColor("#0f172a"),
            spaceAfter=2,
        )
        masthead_sub = ParagraphStyle(
            "MastheadSub",
            fontName="Helvetica-Oblique",
            fontSize=7.5,
            leading=9.5,
            alignment=1,
            textColor=colors.HexColor("#475569"),
            spaceAfter=4,
        )
        page_header = ParagraphStyle(
            "PageHeader",
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=16,
            textColor=colors.HexColor("#0f172a"),
            spaceAfter=2,
        )
        page_sub = ParagraphStyle(
            "PageSub",
            fontName="Helvetica-Oblique",
            fontSize=8,
            leading=10,
            textColor=colors.HexColor("#475569"),
            spaceAfter=6,
        )
        dateline_style = ParagraphStyle(
            "Dateline",
            fontName="Helvetica-Bold",
            fontSize=7.5,
            leading=9,
            textColor=colors.HexColor("#1e293b"),
        )
        headline_style = ParagraphStyle(
            "Headline",
            fontName="Helvetica-Bold",
            fontSize=12,
            leading=15,
            textColor=colors.HexColor("#0a0d13"),
            spaceAfter=2,
        )
        body_style = ParagraphStyle(
            "Body",
            fontName="Times-Roman",
            fontSize=8,
            leading=10.5,
            textColor=colors.HexColor("#1f2937"),
            alignment=4,
            spaceAfter=3,
        )
        item_title = ParagraphStyle(
            "ItemTitle",
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=11,
            textColor=colors.HexColor("#0f172a"),
        )
        item_meta = ParagraphStyle(
            "ItemMeta",
            fontName="Helvetica-Bold",
            fontSize=7,
            leading=9,
            textColor=colors.HexColor("#0891b2"),
        )
        item_summary = ParagraphStyle(
            "ItemSummary",
            fontName="Times-Roman",
            fontSize=7.5,
            leading=10,
            textColor=colors.HexColor("#334155"),
            alignment=4,
        )
        callout_box_text = ParagraphStyle(
            "CalloutBoxText",
            fontName="Helvetica-Bold",
            fontSize=7,
            leading=9,
            textColor=colors.HexColor("#0f172a"),
        )

        date_str = generated_at.strftime("%A, %B %d, %Y • %H:%M UTC")
        story: list[Any] = []

        def render_article_card(
            item: Entry, tag_color: str, tag_label: str, stat_label: str = "VEL"
        ) -> list[Any]:
            src = editorial._get_source_name(item)
            vel = item.analysis.threat_velocity if item.analysis else 50
            sev = item.analysis.severity_index if item.analysis else 50
            stat_val = vel if stat_label == "VEL" else sev
            title_text = f"<b>{html.escape(editorial._clean_title(item.title))}</b>"
            meta_text = (
                f"<font color='{tag_color}'><b>[{tag_label}]</b></font> "
                f"<b>SOURCE:</b> {html.escape(src[:24])} | <b>{stat_label}:</b> {stat_val}/100"
            )
            specs = editorial.extract_technical_specs(item.title, item.summary or "")
            specs_text = (
                f"<font color='#047857'><b>ARCH:</b> {html.escape(specs['size'])}</font> • "
                f"<font color='#4338ca'><b>CTX:</b> {html.escape(specs['ctx'])}</font> • "
                f"<font color='#b45309'><b>QUANT:</b> {html.escape(specs['quant'])}</font> • "
                f"<font color='#0e7490'><b>STACK:</b> {html.escape(specs['engine'])}</font>"
            )
            body_text = html.escape(
                editorial._clean_and_format_summary(
                    item.summary, entry=item, min_words=25, max_words=115
                )
            )
            return [
                Paragraph(meta_text, item_meta),
                Paragraph(title_text, item_title),
                Paragraph(
                    specs_text,
                    ParagraphStyle(
                        "SpecBadge",
                        fontName="Helvetica",
                        fontSize=6.5,
                        leading=8.5,
                        textColor=colors.HexColor("#334155"),
                    ),
                ),
                Spacer(1, 1),
                Paragraph(body_text, item_summary),
                Spacer(1, 4),
            ]

        def make_table(headers: list[str], rows: list[list[Any]], col_widths: list[int]) -> Table:
            data = [[Paragraph(f"<b>{h}</b>", dateline_style) for h in headers]]
            data.extend(
                [[Paragraph(str(cell), item_summary) for cell in row] for row in rows]
            )
            t = Table(data, colWidths=col_widths)
            t.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f1f5f9")),
                        (
                            "LINEBELOW",
                            (0, 0),
                            (-1, -1),
                            0.5,
                            colors.HexColor("#cbd5e1"),
                        ),
                        ("PADDING", (0, 0), (-1, -1), 4),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ]
                )
            )
            return t

        # ═══ PAGE 1: FRONT PAGE ═══
        story.append(
            Table(
                [
                    [
                        Paragraph("THE GLOBAL AI GAZETTE", dateline_style),
                        Paragraph(
                            "WORLDWIDE AI ECOSYSTEM INTELLIGENCE", dateline_style
                        ),
                        Paragraph(
                            f"PAGE 1 OF 10 • EDITION {edition_num}",
                            ParagraphStyle(
                                "R",
                                fontName="Helvetica-Bold",
                                fontSize=7.5,
                                alignment=2,
                                textColor=colors.HexColor("#1e293b"),
                            ),
                        ),
                    ]
                ],
                colWidths=[180, 190, 170],
            )
        )
        story.append(Spacer(1, 2))
        story.append(Paragraph("THE GLOBAL AI GAZETTE", masthead_title))
        story.append(
            Paragraph(
                "Worldwide AI Ecosystem Intelligence • Open Source • Research • Models • Tools • Sovereign AI",
                masthead_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=2,
                color=colors.HexColor("#0f172a"),
                spaceAfter=1,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=0.5,
                color=colors.HexColor("#0f172a"),
                spaceAfter=3,
            )
        )
        story.append(
            Table(
                [
                    [
                        Paragraph(f"<b>{date_str}</b>", dateline_style),
                        Paragraph(
                            f"<b>EDITION NO. {edition_num}</b>",
                            ParagraphStyle(
                                "C",
                                fontName="Helvetica-Bold",
                                fontSize=7.5,
                                alignment=1,
                                textColor=colors.HexColor("#1e293b"),
                            ),
                        ),
                        Paragraph(
                            f"<b>{len(entries)} STORIES ANALYZED</b>",
                            ParagraphStyle(
                                "R",
                                fontName="Helvetica-Bold",
                                fontSize=7.5,
                                alignment=2,
                                textColor=colors.HexColor("#1e293b"),
                            ),
                        ),
                    ]
                ],
                colWidths=[200, 140, 200],
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=0.5,
                color=colors.HexColor("#cbd5e1"),
                spaceAfter=4,
            )
        )

        lead = categorized["lead"]
        if lead:
            lead_vel = lead.analysis.threat_velocity if lead.analysis else 40
            lead_sev = lead.analysis.severity_index if lead.analysis else 50
            lead_vec = (
                lead.analysis.attack_vector
                if lead.analysis
                else "Frontier AI development"
            )
            lead_mit = (
                lead.analysis.mitigation
                if lead.analysis
                else "Evaluate integration into production workflows"
            )
            story.append(
                Paragraph(
                    "<font color='#0891b2'><b>🔥 LEAD STORY</b></font>", dateline_style
                )
            )
            story.append(
                Paragraph(html.escape(editorial._clean_title(lead.title)), headline_style)
            )
            story.append(
                Paragraph(
                    f"Velocity {lead_vel}/100 · Impact {lead_sev}/100 · Source: {html.escape(editorial._get_source_name(lead))}",
                    dateline_style,
                )
            )
            lead_words = (lead.summary or "").split()
            lead_display = " ".join(lead_words[:130]) + (
                "..." if len(lead_words) > 130 else ""
            )
            story.append(Paragraph(html.escape(lead_display), body_style))
            lead_box = Table(
                [
                    [
                        Paragraph(
                            f"<b>INNOVATION:</b> {html.escape(lead_vec)}<br/><b>ACTION:</b> {html.escape(lead_mit)}",
                            callout_box_text,
                        )
                    ]
                ],
                colWidths=[540],
            )
            lead_box.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
                        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                        ("PADDING", (0, 0), (-1, -1), 3),
                    ]
                )
            )
            story.append(lead_box)

        secondary = categorized.get("secondary_anchor")
        if secondary:
            story.append(Spacer(1, 2))
            story.append(
                Paragraph(
                    "<font color='#1e3a8a'><b>⚡ SECONDARY ANCHOR</b></font>",
                    dateline_style,
                )
            )
            story.append(
                Paragraph(
                    html.escape(editorial._clean_title(secondary.title)), headline_style
                )
            )
            sec_words = (secondary.summary or "").split()
            sec_display = " ".join(sec_words[:65]) + (
                "..." if len(sec_words) > 65 else ""
            )
            story.append(Paragraph(html.escape(sec_display), body_style))

        story.append(Spacer(1, 2))
        story.append(Paragraph("<b>⚡ TOP FLASH BULLETINS</b>", page_header))
        bulletin_data = []
        for b in categorized.get("front_page_briefs", [])[:5]:
            vel = b.analysis.threat_velocity if b.analysis else 35
            sum_words = (b.summary or "").split()
            sum_text = " ".join(sum_words[:25]) + ("..." if len(sum_words) > 25 else "")
            bulletin_data.append(
                [
                    Paragraph(
                        f"<font color='#0891b2'><b>[VEL {vel}]</b></font> <b>{html.escape(editorial._clean_title(b.title))}</b> — {html.escape(sum_text)}",
                        item_summary,
                    )
                ]
            )
        if bulletin_data:
            bt = Table(bulletin_data, colWidths=[540])
            bt.setStyle(
                TableStyle(
                    [
                        (
                            "LINEBELOW",
                            (0, 0),
                            (-1, -1),
                            0.5,
                            colors.HexColor("#e2e8f0"),
                        ),
                        ("PADDING", (0, 0), (-1, -1), 2),
                    ]
                )
            )
            story.append(bt)
        story.append(PageBreak())

        # ═══ PAGE 2: EXECUTIVE BRIEFING ═══
        story.append(
            Paragraph("👔 SECTION II: EXECUTIVE AI STRATEGIC BRIEFING", page_header)
        )
        story.append(
            Paragraph(
                "Strategic Horizons & Action Directives for Enterprise Leadership",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        story.append(
            Paragraph(
                "<b>EXECUTIVE MACRO INTELLIGENCE SYNTHESIS:</b> Global enterprise AI adoption is pivoting decisively toward test-time reasoning architectures and private-cloud quantization. Technology leadership must actively balance proprietary frontier model APIs with sovereign, open-weight deployments to reduce token expenditure while strictly sandboxing autonomous agent tool-calling boundaries.",
                body_style,
            )
        )
        story.append(Spacer(1, 3))
        vector_labels = [
            "Model Sourcing & Licensing",
            "Compute & Infrastructure CapEx",
            "Agentic Autonomy & Governance",
            "Inference Latency & Quantization",
            "Open-Source Supply Chain",
            "Data Residency & Sovereignty",
        ]
        matrix_rows = [
            [
                vector_labels[idx % len(vector_labels)],
                editorial._clean_title(item.title)[:40],
                editorial._get_source_name(item)[:15],
                editorial._generate_executive_directive(
                    item, vector=vector_labels[idx % len(vector_labels)]
                )[:70],
            ]
            for idx, item in enumerate(categorized.get("ciso_briefs", [])[:6])
        ]
        story.append(
            make_table(
                ["VECTOR", "DEVELOPMENT", "SOURCE", "DIRECTIVE"],
                matrix_rows,
                [120, 150, 90, 180],
            )
        )
        story.append(Spacer(1, 4))
        for idx, item in enumerate(categorized.get("ciso_briefs", [])[:6], 1):
            vec = vector_labels[(idx - 1) % len(vector_labels)]
            directive = editorial._generate_executive_directive(item, vector=vec)
            story.append(
                Paragraph(
                    f"<b>{idx}. {html.escape(editorial._clean_title(item.title))}:</b> {html.escape(directive)}",
                    ParagraphStyle(
                        "Dir",
                        fontName="Times-Roman",
                        fontSize=8,
                        leading=11,
                        textColor=colors.HexColor("#1f2937"),
                        spaceAfter=4,
                    ),
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 3: TRENDING REPOS ═══
        story.append(
            Paragraph(
                "🚀 SECTION III: TRENDING OPEN-SOURCE AI & GITHUB INNOVATIONS",
                page_header,
            )
        )
        story.append(
            Paragraph(
                "Top GitHub Repositories, Developer Velocity & Architecture Dissections",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        if categorized.get("trending_repos"):
            repo_table_data = [
                [
                    editorial._clean_title(r.title)[:45],
                    editorial._get_source_name(r)[:16],
                    editorial.extract_technical_specs(r.title, r.summary or "")["lang"],
                    f"{r.analysis.threat_velocity if r.analysis else 75}/100",
                    editorial._clean_and_format_summary(
                        r.summary, entry=r, min_words=8, max_words=18
                    ),
                ]
                for r in categorized.get("trending_repos", [])[:6]
            ]
            story.append(
                make_table(
                    [
                        "PROJECT / REPO",
                        "SOURCE",
                        "STACK",
                        "VELOCITY",
                        "CORE ARCHITECTURAL FOCUS",
                    ],
                    repo_table_data,
                    [150, 85, 65, 60, 180],
                )
            )
            story.append(Spacer(1, 4))
        for item in categorized.get("trending_repos", [])[:5]:
            story.extend(
                render_article_card(
                    item,
                    tag_color="#0891b2",
                    tag_label="TRENDING REPO",
                    stat_label="VEL",
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 4: FRONTIER AI MODELS ═══
        story.append(
            Paragraph(
                "🤖 SECTION IV: FRONTIER FOUNDATION MODELS & REASONING BREAKTHROUGHS",
                page_header,
            )
        )
        story.append(
            Paragraph(
                "Reasoning Architectures, Open Weights & Capability Benchmarks",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        if categorized.get("ai_models"):
            model_table_data = [
                [
                    editorial._clean_title(m.title)[:45],
                    editorial._get_source_name(m)[:16],
                    f"{editorial.extract_technical_specs(m.title, m.summary or '')['size']} / {editorial.extract_technical_specs(m.title, m.summary or '')['ctx']}",
                    f"{m.analysis.severity_index if m.analysis else 85}/100",
                    editorial._clean_and_format_summary(
                        m.summary, entry=m, min_words=8, max_words=18
                    ),
                ]
                for m in categorized.get("ai_models", [])[:6]
            ]
            story.append(
                make_table(
                    [
                        "FOUNDATION MODEL",
                        "SOURCE",
                        "SIZE / CTX",
                        "IMPACT",
                        "ARCHITECTURAL HIGHLIGHT",
                    ],
                    model_table_data,
                    [150, 85, 75, 50, 180],
                )
            )
            story.append(Spacer(1, 4))
        for item in categorized.get("ai_models", [])[:5]:
            story.extend(
                render_article_card(
                    item,
                    tag_color="#7c3aed",
                    tag_label="FRONTIER MODEL",
                    stat_label="IMPACT",
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 5: AI RESEARCH ═══
        story.append(
            Paragraph(
                "🔬 SECTION V: TOP AI RESEARCH PAPERS & ARXIV BREAKTHROUGHS",
                page_header,
            )
        )
        story.append(
            Paragraph(
                "Reasoning Paradigms, Multimodal Architectures & Algorithmic Design",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        for item in categorized.get("ai_research", [])[:6]:
            story.extend(
                render_article_card(
                    item, tag_color="#4338ca", tag_label="AI RESEARCH", stat_label="VEL"
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 6: DEVELOPER TOOLS ═══
        story.append(
            Paragraph(
                "🛠️ SECTION VI: DEVELOPER TOOLS, FRAMEWORKS & AI INFRASTRUCTURE",
                page_header,
            )
        )
        story.append(
            Paragraph(
                "Inference Runtimes, Evaluation Frameworks, Vector DBs & Local Execution Engines",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        for item in categorized.get("ai_tools", [])[:6]:
            story.extend(
                render_article_card(
                    item, tag_color="#0d9488", tag_label="AI TOOL", stat_label="VEL"
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 7: SOVEREIGN AI ═══
        story.append(
            Paragraph(
                "🌐 SECTION VII: SOVEREIGN AI & WORLDWIDE REGIONAL ECOSYSTEMS",
                page_header,
            )
        )
        story.append(
            Paragraph(
                "National AI Labs, Regional Models & Sovereign Compute Ecosystems",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        for item in categorized.get("sovereign_ai", [])[:6]:
            c_code = (item.metadata.get("country") if item.metadata else "") or "SOV"
            story.extend(
                render_article_card(
                    item,
                    tag_color="#b91c1c",
                    tag_label=f"SOVEREIGN [{c_code}]",
                    stat_label="VEL",
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 8: AI HARDWARE ═══
        story.append(
            Paragraph(
                "⚡ SECTION VIII: AI HARDWARE, COMPUTE CLUSTERS & SILICON", page_header
            )
        )
        story.append(
            Paragraph(
                "GPU Clusters, Custom Accelerators, Datacenter Infrastructure & Silicon",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        if categorized.get("ai_hardware"):
            hw_table_data = [
                [
                    editorial._clean_title(h.title)[:45],
                    editorial._get_source_name(h)[:16],
                    editorial.extract_technical_specs(h.title, h.summary or "")["thru"],
                    f"{h.analysis.threat_velocity if h.analysis else 75}/100",
                    editorial._clean_and_format_summary(
                        h.summary, entry=h, min_words=8, max_words=18
                    ),
                ]
                for h in categorized.get("ai_hardware", [])[:6]
            ]
            story.append(
                make_table(
                    [
                        "SILICON / SYSTEM",
                        "SOURCE",
                        "COMPUTE SPECS",
                        "VELOCITY",
                        "BENCHMARK / TELEMETRY",
                    ],
                    hw_table_data,
                    [150, 85, 75, 50, 180],
                )
            )
            story.append(Spacer(1, 4))
        for item in categorized.get("ai_hardware", [])[:5]:
            story.extend(
                render_article_card(
                    item, tag_color="#d97706", tag_label="AI HARDWARE", stat_label="VEL"
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 9: AUTONOMOUS AGENTS ═══
        story.append(
            Paragraph(
                "🦾 SECTION IX: AUTONOMOUS AGENTS, MULTI-AGENT SWARMS & ROBOTICS",
                page_header,
            )
        )
        story.append(
            Paragraph(
                "Agent Orchestration, Computer-Use Primitives, Action Models & Robotics",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        if categorized.get("autonomous_agents"):
            agent_table_data = [
                [
                    editorial._clean_title(a.title)[:45],
                    editorial._get_source_name(a)[:16],
                    editorial.extract_technical_specs(a.title, a.summary or "")["engine"],
                    f"{a.analysis.threat_velocity if a.analysis else 75}/100",
                    editorial._clean_and_format_summary(
                        a.summary, entry=a, min_words=8, max_words=18
                    ),
                ]
                for a in categorized.get("autonomous_agents", [])[:6]
            ]
            story.append(
                make_table(
                    [
                        "AGENT / FRAMEWORK",
                        "SOURCE",
                        "PROTOCOL",
                        "VELOCITY",
                        "CORE CAPABILITY DOMAIN",
                    ],
                    agent_table_data,
                    [150, 85, 75, 50, 180],
                )
            )
            story.append(Spacer(1, 4))
        for item in categorized.get("autonomous_agents", [])[:5]:
            story.extend(
                render_article_card(
                    item,
                    tag_color="#059669",
                    tag_label="AGENT SYSTEM",
                    stat_label="VEL",
                )
            )
        story.append(PageBreak())

        # ═══ PAGE 10: OVERFLOW DIGEST ═══
        story.append(
            Paragraph(
                "📋 SECTION X: GLOBAL AI COMMUNITY WIRE & OVERFLOW DIGEST", page_header
            )
        )
        story.append(
            Paragraph(
                "High-velocity AI stories from today's sweep that didn't fit earlier sections",
                page_sub,
            )
        )
        story.append(
            HRFlowable(
                width="100%",
                thickness=1,
                color=colors.HexColor("#0f172a"),
                spaceAfter=5,
            )
        )
        for item in categorized.get("overflow", [])[:8]:
            story.extend(
                render_article_card(
                    item, tag_color="#64748b", tag_label="OVERFLOW", stat_label="VEL"
                )
            )

        story.append(Spacer(1, 6))
        story.append(
            Paragraph(
                f"<b>COLOPHON & SENSOR METHODOLOGY:</b> The Global AI Gazette is compiled autonomously. "
                f"Data is aggregated across authoritative global AI sources including Hugging Face, GitHub Trending, arXiv, and leading AI research lab feeds. "
                f"Edition #{edition_num} • {len(entries)} items processed • {date_str}. All rights reserved.",
                body_style,
            )
        )

        # Build PDF with NumberedCanvas for exact page count
        try:
            doc.build(story, canvasmaker=NumberedCanvas)
        finally:
            story.clear()
            gc.collect()
