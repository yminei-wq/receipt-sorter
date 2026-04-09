#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
レセプトPDF 名前順並び替えツール - Webアプリ版 (v2.0)
Streamlit で動作するWebアプリです。

修正履歴:
  v2.0 - コードレビュー指摘事項を全件修正
    - [重大] フリガナ正規表現: 複数スペース対応
    - [重大] 複数枚レコードのグループ化ロジック改善
    - [中]   同名フリガナの安定ソート（漢字名で二次ソート）
    - [中]   空PDFの検出・警告
    - [中]   session_stateによるダウンロードボタン永続化
    - [中]   PDF二重読み込みの解消
    - [軽微] ひらがな範囲修正、getvalue()重複排除、例外表示改善
"""

import re
import io
import unicodedata
import streamlit as st
import pdfplumber
from pypdf import PdfReader, PdfWriter

# ============================================================
# PDF処理ロジック
# ============================================================

def halfwidth_to_fullwidth(text: str) -> str:
    """半角カタカナを全角カタカナに変換（ソートキー用）"""
    return unicodedata.normalize('NFKC', text)


def extract_furigana(page_text: str):
    """
    ページテキストからフリガナ（半角カタカナ）を抽出する。

    対応パターン:
      - 「（ﾌﾘｶﾞﾅ） ｵｷﾅﾜ ｺﾞﾛｳ」（ラベル付き）
      - 半角カタカナのみの行（フォールバック）
    複数スペースにも対応。
    """
    # 方法1: 「（ﾌﾘｶﾞﾅ）」ラベルの後に続く半角カタカナ
    # \s+ で複数スペースにも対応
    match = re.search(r'（ﾌﾘｶﾞﾅ）\s*([ｦ-ﾟ]+(?:\s+[ｦ-ﾟ]+)*)', page_text)
    if match:
        # 連続スペースを1つに正規化して返す
        name = re.sub(r'\s+', ' ', match.group(1).strip())
        return name

    # 方法2: 半角カタカナのみの行（フォールバック）
    hw_kata_pattern = re.compile(r'^[ｦ-ﾟ]+(?:\s+[ｦ-ﾟ]+)*$')
    for line in page_text.split('\n'):
        line = line.strip()
        if len(line) >= 2 and hw_kata_pattern.match(line):
            return re.sub(r'\s+', ' ', line)
    return None


def extract_kanji_name(page_text: str):
    """
    ページテキストから漢字氏名を抽出する（参考情報用）。
    「氏名 ○○ ○○」の形式を想定。
    """
    # U+3041〜U+309F がひらがな正規範囲（U+3040は制御文字のため除外）
    match = re.search(
        r'氏名\s+([\u4e00-\u9fff\u3041-\u30ff\s]+?)(?:\n|請|被)',
        page_text
    )
    if match:
        return match.group(1).strip()

    # フォールバック: フリガナ行の次の漢字含有行
    lines = page_text.split('\n')
    hw_kata_pattern = re.compile(r'^[ｦ-ﾟ]+(?:\s+[ｦ-ﾟ]+)*$')
    for i, line in enumerate(lines):
        if hw_kata_pattern.match(line.strip()) and i + 1 < len(lines):
            next_line = lines[i + 1].strip()
            if re.search(r'[\u4e00-\u9fff\u3041-\u309f]', next_line):
                return next_line
    return None


def extract_page_position(page_text: str):
    """「X枚中Y枚目」の情報を抽出する。"""
    match = re.search(r'(\d+)\s*枚中\s*(\d+)\s*枚目', page_text)
    if match:
        return int(match.group(1)), int(match.group(2))
    return 1, 1


def process_pdf(uploaded_bytes: bytes) -> tuple:
    """
    PDFを名前順に並び替えてバイト列で返す。

    Returns:
        (sorted_pdf_bytes, logs, person_count)
    """
    logs = []

    # ----- ステップ1: テキスト抽出（pdfplumber 1回だけ）-----
    page_data = []
    with pdfplumber.open(io.BytesIO(uploaded_bytes)) as pdf:
        total_pages = len(pdf.pages)
        logs.append(f"総ページ数: {total_pages}")

        if total_pages == 0:
            logs.append("ページが0件です。PDFファイルを確認してください。")
            return b"", logs, 0

        for i, page in enumerate(pdf.pages):
            text = page.extract_text() or ""
            furigana = extract_furigana(text)
            kanji_name = extract_kanji_name(text)
            total_in_rec, current_in_rec = extract_page_position(text)
            page_data.append({
                'page_index': i,
                'furigana': furigana or '',
                'furigana_fw': halfwidth_to_fullwidth(furigana or ''),
                'kanji_name': kanji_name or '',
                'total_in_record': total_in_rec,
                'current_in_record': current_in_rec,
            })
            name = f"{kanji_name}（{furigana}）" if kanji_name and furigana else (furigana or "不明")
            logs.append(f"  ページ {i+1:3d}: {name}  [{current_in_rec}/{total_in_rec}枚]")

    # ----- ステップ2: 利用者ごとにグループ化 -----
    # 「1枚目」を基準にグループ化し、2枚目以降は直前のレコードに追加
    records = []
    current_record = None
    for data in page_data:
        if data['current_in_record'] == 1:
            # 新しい利用者の1枚目
            if current_record is not None:
                records.append(current_record)
            current_record = {
                'furigana': data['furigana'],
                'furigana_fw': data['furigana_fw'],
                'kanji_name': data['kanji_name'],
                'pages': [data['page_index']],
            }
        elif current_record is not None:
            # 同じ利用者の2枚目以降
            current_record['pages'].append(data['page_index'])
        else:
            # 1枚目なしで2枚目以降が来た場合（不正なPDF）
            # → フリガナ・漢字名が同じ直前レコードがあればそこに追加
            matched = False
            for rec in reversed(records):
                if rec['furigana'] == data['furigana'] and rec['kanji_name'] == data['kanji_name']:
                    rec['pages'].append(data['page_index'])
                    matched = True
                    break
            if not matched:
                current_record = {
                    'furigana': data['furigana'],
                    'furigana_fw': data['furigana_fw'],
                    'kanji_name': data['kanji_name'],
                    'pages': [data['page_index']],
                }
    if current_record is not None:
        records.append(current_record)

    # ----- ステップ3: フリガナ順にソート -----
    # 二次キーとして漢字名を使い、同名フリガナでも安定した並び順にする
    named = sorted(
        [r for r in records if r['furigana_fw']],
        key=lambda r: (r['furigana_fw'], r['kanji_name'])
    )
    unnamed = [r for r in records if not r['furigana_fw']]
    records_sorted = named + unnamed

    logs.append(f"\n利用者数: {len(records_sorted)}名")
    if unnamed:
        logs.append(f"注意: フリガナ不明 {len(unnamed)}名 → 末尾に配置")

    logs.append("\n並び替え後の順序:")
    for i, rec in enumerate(records_sorted, 1):
        furigana_disp = rec['furigana'] if rec['furigana'] else "（不明）"
        kanji_disp = f" / {rec['kanji_name']}" if rec['kanji_name'] else ""
        pages_disp = f"（{len(rec['pages'])}ページ）" if len(rec['pages']) > 1 else ""
        logs.append(f"  {i:3d}. {furigana_disp}{kanji_disp} {pages_disp}")

    # ----- ステップ4: ソート済みPDFを出力（pypdf で1回だけ読む）-----
    reader = PdfReader(io.BytesIO(uploaded_bytes))
    writer = PdfWriter()
    for rec in records_sorted:
        for page_idx in rec['pages']:
            writer.add_page(reader.pages[page_idx])

    output_buf = io.BytesIO()
    writer.write(output_buf)
    return output_buf.getvalue(), logs, len(records_sorted)


# ============================================================
# Streamlit UI
# ============================================================

st.set_page_config(
    page_title="レセプトPDF 名前順並び替えツール",
    page_icon="📋",
    layout="centered",
)

st.title("📋 レセプトPDF 名前順並び替えツール")
st.caption("介護給付費明細書PDFを被保険者のフリガナ（50音）順に並び替えます")

st.divider()

# ファイルアップロード
uploaded_file = st.file_uploader(
    "① 並び替えるPDFをアップロードしてください",
    type=["pdf"],
    help="介護給付費明細書（様式第二）のPDFファイルを選択してください",
)

if uploaded_file is not None:
    # ファイル情報の表示（getvalue() は1回だけ呼ぶ）
    pdf_bytes = uploaded_file.getvalue()
    file_size_kb = len(pdf_bytes) / 1024
    st.success(f"ファイルを受け取りました: **{uploaded_file.name}**（{file_size_kb:.1f} KB）")

    st.divider()

    if st.button("▶ 並び替えを実行する", type="primary", use_container_width=True):
        with st.spinner("処理中です。しばらくお待ちください..."):
            try:
                sorted_pdf_bytes, logs, count = process_pdf(pdf_bytes)

                if count == 0:
                    st.warning("ページが見つかりませんでした。PDFファイルを確認してください。")
                    with st.expander("処理ログを見る"):
                        st.code("\n".join(logs), language=None)
                else:
                    # session_state に保存して再実行後もダウンロード可能にする
                    base_name = uploaded_file.name.rsplit(".", 1)[0]
                    st.session_state["sorted_pdf"] = sorted_pdf_bytes
                    st.session_state["sorted_filename"] = f"{base_name}_名前順.pdf"
                    st.session_state["sorted_count"] = count
                    st.session_state["sorted_logs"] = logs

            except ValueError as e:
                st.error(f"PDFの読み込みに失敗しました: {e}")
            except Exception as e:
                st.error(f"予期しないエラーが発生しました: {type(e).__name__}: {e}")

    # session_state からダウンロードボタンを表示（ページ再実行後も消えない）
    if "sorted_pdf" in st.session_state:
        count = st.session_state["sorted_count"]
        st.success(f"並び替えが完了しました！（{count}名）")

        st.download_button(
            label="⬇️  並び替え済みPDFをダウンロード",
            data=st.session_state["sorted_pdf"],
            file_name=st.session_state["sorted_filename"],
            mime="application/pdf",
            use_container_width=True,
            type="primary",
        )

        with st.expander("処理ログを見る"):
            st.code("\n".join(st.session_state["sorted_logs"]), language=None)

st.divider()
st.caption("このツールはブラウザからPDFをアップロードして処理します。処理後のデータはサーバーに保存されません。")
