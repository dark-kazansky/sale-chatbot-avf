#!/usr/bin/env python3
"""
Compiling Pipeline.
Reads raw crawled markdown from documents/raw/, filters relevant pages,
sends to LLM with a compiling skill, outputs a single compiled knowledge file.

Two modes (selected with --mode):
  • product       → extract product info  → documents/wiki/msb-products-compiled.md
                    (skill: skills/product_compiling/SKILL.md)
  • organization  → extract company/org info (intro, vision, leadership, governance,
                    shareholding, awards, ESG) → documents/wiki/msb-organization-compiled.md
                    (skill: skills/organization_compiling/SKILL.md)

Supports incremental updates: if the compiled file exists, detects changes
in raw files and only updates the affected sections. Each mode keeps its own
manifest, so the two modes never clobber each other.

Usage:
    python -m src.compile_pipeline                          # product, full or incremental
    python -m src.compile_pipeline --mode organization      # organization compile
    python -m src.compile_pipeline --full                   # force full recompile
    python -m src.compile_pipeline --mode organization --full
    python -m src.compile_pipeline --filter "the"           # only matching files
"""

import argparse
import os
import re
import json
import hashlib
import boto3
from pathlib import Path
from dotenv import load_dotenv

# ── Config ──
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

RAW_DIR = PROJECT_ROOT / "documents" / "raw"
SKILLS_DIR = PROJECT_ROOT / "skills"
WIKI_DIR = PROJECT_ROOT / "documents" / "wiki"

# ── Bedrock (Claude) ──
BEDROCK_REGION = os.getenv("AWS_REGION", "ap-southeast-1")
BEDROCK_MODEL_ID = os.getenv("OPUS_ARN", "")  # Default: Opus for compile
BEDROCK_MODEL_LABEL = "claude-opus-4"

# ══════════════════════════════════════════════════════════════
# Mode filters (which raw pages each mode cares about)
# ══════════════════════════════════════════════════════════════

# Product-relevant path patterns (Vietnamese site structure).
# Order matters: each file is assigned to the FIRST matching category, so more
# specific patterns must precede broader ones. Each entry maps a URL-path
# pattern → the display category name used as the top-level `# heading` and fed
# to the per-category merge pass.
PRODUCT_CATEGORIES = [
    ("khach-hang-ca-nhan-the", "Sản phẩm Thẻ MSB"),
    ("khach-hang-ca-nhan-vay", "Sản phẩm Vay MSB"),
    ("khach-hang-ca-nhan-tiet-kiem", "Sản phẩm Tiết kiệm & Tiền gửi MSB"),
    ("khach-hang-ca-nhan-tai-khoan", "Tài khoản Thanh toán MSB"),
    ("khach-hang-ca-nhan-bao-hiem", "Sản phẩm Bảo hiểm MSB"),
    ("khach-hang-ca-nhan-dau-tu", "Sản phẩm Đầu tư MSB"),
    ("khach-hang-ca-nhan-ngan-hang-so", "Ngân hàng số MSB"),
    ("khach-hang-ca-nhan-chuyen-va-nhan-tien", "Dịch vụ Chuyển & Nhận tiền MSB"),
    ("khach-hang-doanh-nghiep-tai-tro", "Tài trợ Thương mại (Doanh nghiệp)"),
    ("khach-hang-doanh-nghiep-thanh-toan", "Thanh toán & Quản lý dòng tiền (Doanh nghiệp)"),
    ("khach-hang-doanh-nghiep-nganh-nghe", "Giải pháp theo Ngành nghề (Doanh nghiệp)"),
    ("khach-hang-doanh-nghiep-ngoai-hoi", "Ngoại hối & Phái sinh (Doanh nghiệp)"),
    ("dinh-che-tai-chinh", "Dịch vụ Định chế Tài chính"),
]

# Backwards-compatible flat list of include patterns (used by get_files()).
PRODUCT_PATTERNS = [pat for pat, _ in PRODUCT_CATEGORIES]


def categorize_file(name: str) -> tuple[str, str] | None:
    """Return (pattern, category_name) for the first category whose pattern
    matches this filename, or None if it matches no product category."""
    lname = name.lower()
    for pat, cat in PRODUCT_CATEGORIES:
        if pat in lname:
            return pat, cat
    return None

# Skip patterns for product mode (noise + non-product sections)
PRODUCT_SKIP_PATTERNS = [
    "jobs-msb",
    "author-",
    "category-",
    "search-",
    "sitemap",
    "user-settings",
    "login",
    "register",
    "ebank-",
    "digibank-",
    "35nam-",
    "d-innovation",
    "help-msb",
    "mkt-msb",
    "uudai-msb",
    "careers",
    "tuyen-dung",
    "nha-dau-tu",
    "tin-tuc-va-su-kien",
    "about-us",
    "en-",
    "so-do-website",
    "documents-2012",
]

# Organization-relevant path patterns (About Us / Investor Relations, VI + EN)
ORG_PATTERNS = [
    "ve-msb",
    "ve-chung-toi",
    "about-us",
    "investor",
    "nha-dau-tu",
]

# Skip patterns for organization mode: drop transient news/promo/login subpages
# that live under the same About-Us / IR path prefixes.
ORG_SKIP_PATTERNS = [
    "news-events",
    "tin-tuc-va-su-kien",
    "promotion",
    "login",
    "dang-nhap",
    "nhip-song",
    "so-do-website",
    "sitemap",
    "author-",
    "category-",
    "search-",
    "user-settings",
    "careers",
    "tuyen-dung",
    "jobs-msb",
]

# ══════════════════════════════════════════════════════════════
# Prompt templates (placeholders are substituted at call time)
# ══════════════════════════════════════════════════════════════

PRODUCT_COMPILE_PROMPT = """Phân tích trang web sản phẩm ngân hàng MSB bên dưới và trích xuất thông tin sản phẩm.

CẤP ĐỘ HEADING (BẮT BUỘC):
- Mỗi sản phẩm bắt đầu bằng heading cấp 3: `### <Tên sản phẩm>` (ví dụ: `### MSB Mastercard World Elite`).
- TUYỆT ĐỐI KHÔNG tự thêm heading danh mục cấp 1 (`#`) hay phân nhóm cấp 2 (`##`) — phần phân cấp danh mục sẽ được ghép ở bước sau. Chỉ xuất từ cấp `###` trở xuống.
- Dưới mỗi `### sản phẩm`, liệt kê chi tiết bằng bullet với thuộc tính in đậm: `- **Loại thẻ:** ...`, `- **Phí thường niên:** ...`, v.v. Dùng bullet con thụt lề cho danh sách phụ.

QUY TẮC OUTPUT (BẮT BUỘC):
- Output CHỈ chứa các khối `### sản phẩm` + chi tiết. TUYỆT ĐỐI KHÔNG viết lời dẫn, phân tích, nhận xét hay giải thích (KHÔNG: "Sau khi phân tích...", "Dưới đây là...", "Tôi nhận thấy...", "Dựa trên trang web...").
- Trang danh mục/landing liệt kê nhiều sản phẩm: VẪN trích xuất mỗi sản phẩm thành một khối `###` (dù chỉ có mô tả ngắn) — bước hợp nhất sau sẽ gộp với bản chi tiết.
- CHỈ trả về CHÍNH XÁC một từ SKIP khi trang KHÔNG có sản phẩm thực chất nào (chỉ banner quảng cáo, tin tức, khuyến mãi, hoặc điều hướng).
- KHÔNG thêm ghi chú meta như "Ghi chú: trang này...", "Lưu ý: tài liệu nguồn không cung cấp...", "(thông tin bị cắt trong nguồn)".

NỘI DUNG TRÍCH XUẤT:
- Chỉ thông tin SẢN PHẨM: tên, đặc điểm, phí, lãi suất, hạn mức, điều kiện, ưu đãi, đối tượng, hồ sơ.
- Bỏ qua: navigation, footer, quảng cáo, mục "Sản phẩm liên quan"/cross-references, và bản tóm tắt "DANH MỤC"/"PHÂN TÍCH" chỉ lặp lại sản phẩm đã có chi tiết.
- Mỗi sản phẩm chỉ xuất hiện MỘT LẦN với thông tin đầy đủ nhất.

Ngôn ngữ output: Tiếng Việt.

--- RAW DATA ---
{{CHUNK}}
--- END ---"""

PRODUCT_MERGE_PROMPT = """Bên dưới là nhiều khối sản phẩm MSB thuộc CÙNG MỘT danh mục "{{CATEGORY}}" (trích xuất từ các trang web khác nhau).
Hãy hợp nhất thành MỘT cây phân cấp DUY NHẤT cho danh mục này theo đúng cấu trúc 3 cấp:

CẤU TRÚC PHÂN CẤP (BẮT BUỘC):
- Cấp 1 `#`  = TÊN DANH MỤC: dùng chính xác `# {{CATEGORY}}`
- Cấp 2 `##` = PHÂN NHÓM trong danh mục (ví dụ với Thẻ: `## Thẻ tín dụng`, `## Thẻ ghi nợ`, `## Thẻ trả trước`; với Vay: `## Vay tín chấp`, `## Vay thế chấp`; với Tiết kiệm: theo loại tiền gửi; v.v.). Tự phân nhóm hợp lý dựa trên bản chất sản phẩm.
- Cấp 3 `###` = TÊN SẢN PHẨM cụ thể (ví dụ `### MSB Mastercard World Elite`)
- Dưới mỗi sản phẩm: chi tiết bằng bullet, thuộc tính in đậm (`- **Phí thường niên:** ...`).

QUY TẮC HỢP NHẤT:
1. LOẠI BỎ TRÙNG LẶP: Nếu cùng một sản phẩm xuất hiện nhiều lần (kể cả khi một bản chỉ là tóm tắt ngắn từ trang danh mục và một bản là chi tiết đầy đủ từ trang riêng), GỘP thành MỘT mục `###` duy nhất, GIỮ thông tin đầy đủ và chi tiết nhất. KHÔNG để lại bản tóm tắt ngắn song song với bản chi tiết.
2. LOẠI BỎ NOISE: Xóa mọi mục "Sản phẩm liên quan", bản tóm tắt "DANH MỤC"/"PHÂN TÍCH" chỉ lặp lại tên sản phẩm, và disclaimers "Lưu ý: Trang này...".
3. MỖI SẢN PHẨM CHỈ 1 HEADING `###`: Không lặp lại sản phẩm dưới bất kỳ hình thức nào.
4. KHÔNG viết lời dẫn/nhận xét. Output CHỈ là cây markdown bắt đầu bằng `# {{CATEGORY}}`.

Ngôn ngữ: Tiếng Việt.

--- SECTIONS TO MERGE ---
{{COMBINED}}
--- END ---"""

PRODUCT_UPDATE_PROMPT = """Bạn có tài liệu sản phẩm MSB đã biên soạn (EXISTING DOCUMENT) và danh sách các thay đổi từ website (CHANGES).

Nhiệm vụ:
1. Đọc tài liệu hiện tại
2. Áp dụng các thay đổi:
   - Trang mới → Trích xuất thông tin sản phẩm, bổ sung vào đúng danh mục
   - Trang cập nhật → Cập nhật thông tin đã thay đổi (phí, ưu đãi, điều kiện, etc.)
   - Trang xóa → Loại bỏ sản phẩm không còn tồn tại
3. Trả về TOÀN BỘ tài liệu đã cập nhật (không chỉ phần thay đổi)

GIỮ NGUYÊN cấu trúc phân cấp 3 cấp của tài liệu hiện tại:
  `# Danh mục` → `## Phân nhóm` → `### Tên sản phẩm` → bullet chi tiết (thuộc tính in đậm).
Sản phẩm mới phải đặt vào đúng `# Danh mục`/`## Phân nhóm`. Mỗi sản phẩm chỉ một heading `###`, KHÔNG tạo bản tóm tắt trùng lặp.
Ngôn ngữ: Tiếng Việt.

--- EXISTING DOCUMENT ---
{{EXISTING}}
--- END EXISTING ---

--- CHANGES ---
{{CHANGES}}
--- END CHANGES ---"""

ORG_COMPILE_PROMPT = """Phân tích các trang giới thiệu / quan hệ nhà đầu tư của MSB bên dưới và trích xuất thông tin TỔ CHỨC theo định dạng cây phân cấp (hierarchy markdown).

Chỉ trích xuất thông tin về TỔ CHỨC:
- Giới thiệu công ty (tên pháp lý, hình thức, ngày & nơi thành lập, trụ sở, mã chứng khoán, vốn điều lệ, quy mô mạng lưới/nhân sự, hotline)
- Tầm nhìn, Sứ mệnh, Thông điệp thương hiệu (slogan)
- Giá trị cốt lõi
- Lịch sử & các cột mốc phát triển
- Ban lãnh đạo (Hội đồng Quản trị / Ban Điều hành / Ban Kiểm soát): họ tên, chức danh, thời gian, kinh nghiệm, học vấn
- Quản trị ngân hàng (ủy ban, báo cáo quản trị, khung pháp lý)
- Cơ cấu cổ đông (tỷ lệ trong/ngoài nước, cổ đông lớn)
- Giải thưởng & ghi nhận (năm, tên giải, tổ chức trao)
- Phát triển bền vững / ESG
- Liên hệ & Quan hệ nhà đầu tư

TUYỆT ĐỐI KHÔNG trích xuất:
- Sản phẩm (thẻ, vay, tiết kiệm, bảo hiểm...) — thuộc skill product_compiling
- Khuyến mãi, tin tức nhất thời, hướng dẫn đăng nhập
- Navigation, footer, quảng cáo
- Mục "Sản phẩm liên quan" hoặc cross-references đến sản phẩm

Nếu cùng một thông tin (cùng lãnh đạo, cùng giải thưởng, cùng cột mốc) xuất hiện ở cả trang tiếng Việt và tiếng Anh, GỘP thành MỘT mục duy nhất.

CẤP ĐỘ HEADING (BẮT BUỘC):
- Gắn mỗi khối thông tin vào ĐÚNG facet bằng heading cấp 2: `## <Tên facet>`. Dùng đúng các tên facet chuẩn sau (chỉ xuất facet nào trang thực sự có dữ liệu):
  `## Hồ sơ Pháp lý & Giới thiệu`, `## Tầm nhìn, Sứ mệnh & Thương hiệu`, `## Giá trị Cốt lõi`, `## Lịch sử & Cột mốc`, `## Ban Lãnh đạo`, `## Quản trị Ngân hàng`, `## Cơ cấu Cổ đông`, `## Giải thưởng & Ghi nhận`, `## Phát triển Bền vững (ESG)`, `## Liên hệ & Quan hệ Nhà đầu tư`
- TUYỆT ĐỐI KHÔNG tự thêm heading cấp 1 (`#`) — phần khung hồ sơ tổng sẽ được ghép ở bước sau.
- Trong facet Ban Lãnh đạo: mỗi người một dòng bullet riêng, gom theo cơ quan (HĐQT / Ban Điều hành / Ban Kiểm soát). Trong Giải thưởng: gom theo năm. Trong Cơ cấu Cổ đông: giữ nguyên % và ngày chốt.

QUY TẮC OUTPUT (BẮT BUỘC):
- Output CHỈ chứa các khối `## facet` + chi tiết. KHÔNG viết lời dẫn/phân tích ("Sau khi phân tích...", "Dưới đây là...").
- Nếu trang KHÔNG có thông tin tổ chức thực chất (chỉ navigation/tin tức/khuyến mãi), trả về CHÍNH XÁC một từ: SKIP
- KHÔNG thêm ghi chú meta về nguồn ("Lưu ý: trang này...", "(thông tin bị cắt)").

Giữ nguyên số liệu, ngày tháng, tỷ lệ %, tên riêng và tên pháp lý.
Ngôn ngữ output: Tiếng Việt.

--- RAW DATA ---
{{CHUNK}}
--- END ---"""

ORG_MERGE_PROMPT = """Bên dưới là nhiều khối thông tin tổ chức MSB trích xuất từ các trang khác nhau (gồm cả tiếng Việt và tiếng Anh, cùng một sự thật thường lặp lại ở cả hai ngôn ngữ).
Hãy hợp nhất thành MỘT hồ sơ doanh nghiệp DUY NHẤT theo cấu trúc phân cấp facet sau:

CẤU TRÚC PHÂN CẤP (BẮT BUỘC):
- Cấp 1 `#`  = TÊN FACET. Dùng CHÍNH XÁC bộ facet và thứ tự sau (BỎ facet nào không có dữ liệu, KHÔNG thêm facet ngoài danh sách):
  `# Hồ sơ Pháp lý & Giới thiệu` → `# Tầm nhìn, Sứ mệnh & Thương hiệu` → `# Giá trị Cốt lõi` → `# Lịch sử & Cột mốc` → `# Ban Lãnh đạo` → `# Quản trị Ngân hàng` → `# Cơ cấu Cổ đông` → `# Giải thưởng & Ghi nhận` → `# Phát triển Bền vững (ESG)` → `# Liên hệ & Quan hệ Nhà đầu tư`
- Cấp 2 `##` = phân nhóm trong facet, khi hợp lý:
    • Ban Lãnh đạo → `## Hội đồng Quản trị`, `## Ban Điều hành`, `## Ban Kiểm soát` (mỗi người một bullet, KHÔNG gộp hai người).
    • Giải thưởng & Ghi nhận → gom theo năm: `## 2025`, `## 2024`… (mới nhất trước).
    • Cơ cấu Cổ đông → `## Cơ cấu sở hữu`, `## Cổ đông lớn`.
- Cấp 3+ / bullet: chi tiết, thuộc tính in đậm (`- **Vốn điều lệ:** ...`).

QUY TẮC HỢP NHẤT:
1. GỘP TRÙNG LẶP ĐA NGÔN NGỮ: Cùng một lãnh đạo / cột mốc / giải thưởng / số liệu xuất hiện ở bản tiếng Việt và tiếng Anh → MỘT mục duy nhất, giữ chi tiết đầy đủ nhất. KHÔNG để một người/giải thưởng xuất hiện hai lần.
2. GIỮ NGUYÊN số liệu, ngày tháng, tỷ lệ %, tên riêng, tên pháp lý, mã chứng khoán — KHÔNG làm tròn, KHÔNG suy diễn.
3. Mỗi facet chỉ xuất hiện MỘT lần dưới đúng một heading `#`.
4. KHÔNG viết lời dẫn/nhận xét. Output CHỈ là cây markdown bắt đầu bằng `# Hồ sơ Pháp lý & Giới thiệu`.

Ngôn ngữ: Tiếng Việt.

--- SECTIONS TO MERGE ---
{{COMBINED}}
--- END ---"""

ORG_UPDATE_PROMPT = """Bạn có hồ sơ tổ chức MSB đã biên soạn (EXISTING DOCUMENT) và danh sách các thay đổi từ website (CHANGES).

Nhiệm vụ:
1. Đọc tài liệu hiện tại
2. Áp dụng các thay đổi:
   - Trang mới → Trích xuất thông tin tổ chức, bổ sung vào đúng nhóm
   - Trang cập nhật → Cập nhật thông tin đã thay đổi (lãnh đạo, cổ đông, giải thưởng, số liệu, cột mốc, etc.)
   - Trang xóa → Loại bỏ thông tin không còn phù hợp
3. Trả về TOÀN BỘ tài liệu đã cập nhật (không chỉ phần thay đổi)

GIỮ NGUYÊN cấu trúc phân cấp facet của tài liệu hiện tại:
  `# Facet` (Hồ sơ Pháp lý, Ban Lãnh đạo, Giải thưởng…) → `## Phân nhóm` (cơ quan/năm/loại) → bullet chi tiết (thuộc tính in đậm).
Thông tin mới phải đặt vào đúng `# Facet`/`## Phân nhóm`. Mỗi lãnh đạo/giải thưởng chỉ một mục, KHÔNG tạo bản trùng lặp đa ngôn ngữ.
Giữ nguyên số liệu / ngày tháng / tỷ lệ %.
Ngôn ngữ: Tiếng Việt.

--- EXISTING DOCUMENT ---
{{EXISTING}}
--- END EXISTING ---

--- CHANGES ---
{{CHANGES}}
--- END CHANGES ---"""

# ══════════════════════════════════════════════════════════════
# Mode configuration
# ══════════════════════════════════════════════════════════════

MODE_CONFIGS = {
    "product": {
        "name": "product",
        "label": "MSB Product Compiling Pipeline",
        "title": "MSB - Danh mục Sản phẩm (Compiled)",
        "skill_path": SKILLS_DIR / "product_compiling" / "SKILL.md",
        "output": WIKI_DIR / "msb-products-compiled.md",
        "manifest": PROJECT_ROOT / "documents" / ".compile_manifest.json",
        "include_patterns": PRODUCT_PATTERNS,
        "skip_patterns": PRODUCT_SKIP_PATTERNS,
        "auto_filter_desc": "auto (product pages only)",
        "compile_prompt": PRODUCT_COMPILE_PROMPT,
        "merge_prompt": PRODUCT_MERGE_PROMPT,
        "update_prompt": PRODUCT_UPDATE_PROMPT,
        "categorize": categorize_file,  # group files into category trees before merge
    },
    "organization": {
        "name": "organization",
        "label": "MSB Organization Compiling Pipeline",
        "title": "MSB - Hồ sơ Tổ chức (Compiled)",
        "skill_path": SKILLS_DIR / "organization_compiling" / "SKILL.md",
        "output": WIKI_DIR / "msb-organization-compiled.md",
        "manifest": PROJECT_ROOT / "documents" / ".compile_manifest_org.json",
        "include_patterns": ORG_PATTERNS,
        "skip_patterns": ORG_SKIP_PATTERNS,
        "auto_filter_desc": "auto (organization pages only)",
        "compile_prompt": ORG_COMPILE_PROMPT,
        "merge_prompt": ORG_MERGE_PROMPT,
        "update_prompt": ORG_UPDATE_PROMPT,
        "merge_global": True,  # one global facet merge across all files (dedups VI/EN)
    },
}


def load_skill(cfg: dict) -> str:
    return cfg["skill_path"].read_text(encoding="utf-8")


def get_files(cfg: dict, filter_pattern: str | None = None) -> list[Path]:
    """Get filtered list of mode-relevant raw markdown files."""
    all_files = sorted(RAW_DIR.glob("*.md"))
    result = []

    for f in all_files:
        name = f.name.lower()

        # Skip noise
        if any(skip in name for skip in cfg["skip_patterns"]):
            continue

        # If custom filter specified, use that
        if filter_pattern:
            if filter_pattern.lower() in name:
                result.append(f)
            continue

        # Otherwise, match mode include patterns
        if any(pat in name for pat in cfg["include_patterns"]):
            result.append(f)

    return result


def chunk_files(files: list[Path], max_chars: int = 80000) -> list[str]:
    """
    Group files into chunks that fit within token limits.
    ~80k chars ≈ ~20k tokens, leaving room for system prompt + output.
    """
    chunks = []
    current_chunk = ""

    for f in files:
        content = f.read_text(encoding="utf-8", errors="replace")
        # Skip very short files
        if len(content.strip()) < 100:
            continue

        entry = f"\n\n{'='*60}\n📄 FILE: {f.name}\n{'='*60}\n\n{content.strip()}\n"

        if len(current_chunk) + len(entry) > max_chars:
            if current_chunk:
                chunks.append(current_chunk)
            current_chunk = entry
        else:
            current_chunk += entry

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


def call_llm(system_prompt: str, user_content: str, max_tokens: int = 16000) -> str:
    """Call Bedrock (Claude Opus) for compilation with extended timeout and retries."""
    from botocore.config import Config

    bedrock = boto3.client(
        "bedrock-runtime",
        region_name=BEDROCK_REGION,
        config=Config(
            read_timeout=600,       # 10 minutes — Opus on large chunks can be slow
            connect_timeout=30,
            retries={"max_attempts": 3, "mode": "adaptive"},
        ),
    )

    body = json.dumps({
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "system": system_prompt,
        "messages": [
            {"role": "user", "content": user_content},
        ],
    })

    response = bedrock.invoke_model(
        modelId=BEDROCK_MODEL_ID,
        contentType="application/json",
        accept="application/json",
        body=body,
    )

    result = json.loads(response["body"].read())
    return result["content"][0]["text"]


def compile_chunks(cfg: dict, skill: str, chunks: list[str]) -> list[str]:
    """Send each chunk to LLM for extraction, return compiled sections."""
    sections = []

    for i, chunk in enumerate(chunks):
        print(f"   🔄 Compiling chunk {i+1}/{len(chunks)} ({len(chunk)//1000}k chars)...", flush=True)

        user_msg = cfg["compile_prompt"].replace("{{CHUNK}}", chunk)

        result = call_llm(skill, user_msg)
        sections.append(result)
        print(f"   ✅ Chunk {i+1} done ({len(result)//1000}k chars output)")

    return sections


def merge_sections(cfg: dict, skill: str, sections: list[str], category: str | None = None,
                   max_tokens: int = 16000) -> str:
    """Merge per-file extractions into one cohesive (optionally category-scoped)
    block: dedups products and builds the category → subcategory → product tree."""
    combined = "\n\n---\n\n".join(sections)

    user_msg = cfg["merge_prompt"].replace("{{COMBINED}}", combined)
    if category is not None:
        user_msg = user_msg.replace("{{CATEGORY}}", category)

    label = f'"{category}"' if category else "final document"
    print(f"   🔄 Merging {len(sections)} sections into {label}...", flush=True)
    result = call_llm(skill, user_msg, max_tokens=max_tokens)
    print(f"   ✅ Merge done ({len(result)//1000}k chars)")
    return result


# ══════════════════════════════════════════════════════════════
# Manifest & Incremental Update
# ══════════════════════════════════════════════════════════════


def file_hash(path: Path) -> str:
    """Compute MD5 hash of a file."""
    return hashlib.md5(path.read_bytes()).hexdigest()


def load_manifest(cfg: dict) -> dict:
    """Load the previous compile manifest for this mode."""
    manifest_path = cfg["manifest"]
    if manifest_path.exists():
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    return {}


def save_manifest(cfg: dict, files: list[Path]):
    """Save current file hashes to this mode's manifest."""
    manifest = {str(f.name): file_hash(f) for f in files}
    cfg["manifest"].write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")


def detect_changes(cfg: dict, files: list[Path]) -> dict:
    """
    Compare current files against manifest.
    Returns: {"added": [...], "modified": [...], "removed": [...]}
    """
    old_manifest = load_manifest(cfg)
    current = {f.name: file_hash(f) for f in files}

    added = [f for f in files if f.name not in old_manifest]
    modified = [f for f in files if f.name in old_manifest and current[f.name] != old_manifest[f.name]]
    removed = [name for name in old_manifest if name not in current]

    return {"added": added, "modified": modified, "removed": removed}


def incremental_update(cfg: dict, skill: str, compiled_path: Path, changes: dict) -> str:
    """
    Read existing compiled doc, send changes to LLM to produce updated version.
    """
    existing_compiled = compiled_path.read_text(encoding="utf-8")

    # Build the "changes" content
    change_parts = []

    if changes["added"]:
        change_parts.append("## TRANG MỚI THÊM (cần bổ sung vào tài liệu):\n")
        for f in changes["added"]:
            content = f.read_text(encoding="utf-8", errors="replace")
            if len(content.strip()) > 100:
                change_parts.append(f"\n### FILE: {f.name}\n{content.strip()[:15000]}\n")

    if changes["modified"]:
        change_parts.append("\n## TRANG ĐÃ CẬP NHẬT (cần cập nhật thông tin mới):\n")
        for f in changes["modified"]:
            content = f.read_text(encoding="utf-8", errors="replace")
            if len(content.strip()) > 100:
                change_parts.append(f"\n### FILE: {f.name}\n{content.strip()[:15000]}\n")

    if changes["removed"]:
        change_parts.append("\n## TRANG ĐÃ XÓA (cần loại bỏ thông tin liên quan):\n")
        for name in changes["removed"]:
            change_parts.append(f"- {name}\n")

    changes_text = "\n".join(change_parts)

    user_msg = cfg["update_prompt"].replace("{{EXISTING}}", existing_compiled).replace("{{CHANGES}}", changes_text)

    print(f"   🔄 Sending incremental update to LLM ({len(user_msg)//1000}k chars)...", flush=True)
    result = call_llm(skill, user_msg)
    print(f"   ✅ Update done ({len(result)//1000}k chars)")
    return result


# ══════════════════════════════════════════════════════════════
# Output cleanup (deterministic safety-net for LLM noise)
# ══════════════════════════════════════════════════════════════

# LLM narration lead-ins that sometimes precede the actual extraction
_NARRATION_HINTS = (
    "sau khi phân tích", "dựa trên phân tích", "sau khi xem xét",
    "tôi nhận thấy", "dưới đây là", "phân tích trang web",
    "based on the analysis", "here is the", "after analyzing",
)

# Inline meta-commentary lines about the SOURCE (not the product) — safe to drop
_META_LINE_RE = [
    re.compile(r"^\s*\*{0,2}ghi chú\s*:.*(banner|nguồn|trang|tài liệu|pdf|tóm tắt|blog|tin tức).*$", re.IGNORECASE),
    re.compile(r"^\s*>?\s*\*{0,2}lưu ý\s*:.*(nguồn|trang này|tài liệu|pdf|không cung cấp|không chứa|chỉ là kho|banner).*$", re.IGNORECASE),
    re.compile(r"^\s*\*?\(.*(thông tin bị cắt|bị cắt trong nguồn|truncated).*?\)\*?\s*$", re.IGNORECASE),
]

# Section headings that are pure noise (banner/suggestion re-listings)
_NOISE_HEADING_RE = re.compile(r"(banner gợi ý|dạng banner|gợi ý sản phẩm)", re.IGNORECASE)


def _strip_meta(text: str) -> str:
    """Remove LLM narration, source-commentary notes, and banner-suggestion
    sections from a per-file extraction. Deterministic and conservative —
    only strips patterns that are clearly meta, never product data."""
    lines = text.split("\n")

    # 1. Drop a leading narration paragraph (everything before the first
    #    markdown heading / bullet), but ONLY if it looks like narration.
    first_content = 0
    for idx, line in enumerate(lines):
        s = line.strip()
        if s.startswith("#") or s.startswith("- ") or s.startswith("* "):
            first_content = idx
            break
    lead = " ".join(l.strip().lower() for l in lines[:first_content])
    if first_content > 0 and any(h in lead for h in _NARRATION_HINTS):
        lines = lines[first_content:]

    # 2. Drop banner/suggestion sections (heading + body until next same/higher heading)
    out = []
    skip_level = None
    for line in lines:
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            level = len(m.group(1))
            title = m.group(2)
            if skip_level is not None and level <= skip_level:
                skip_level = None  # exited the skipped section
            if skip_level is None and _NOISE_HEADING_RE.search(title):
                skip_level = level
                continue  # drop the noise heading itself
        if skip_level is not None:
            continue
        # 3. Drop inline source-commentary meta lines
        if any(rx.match(line) for rx in _META_LINE_RE):
            continue
        # 3b. Strip inline "(thông tin bị cắt...)" fragments embedded in bullets
        line = re.sub(r"\s*\*?\((?:[^()]*?)(?:thông tin bị cắt|bị cắt trong nguồn|truncated)(?:[^()]*?)\)\*?", "", line, flags=re.IGNORECASE)
        out.append(line)

    # Collapse 3+ blank lines into 2
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return cleaned.strip()


# ══════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════

def _extract_file(cfg: dict, skill: str, file: Path, idx: int, total: int) -> str | None:
    """Extract one raw file into `### product` blocks. Returns cleaned text,
    or None if the file is too short, errors, or yields no substantive product."""
    content = file.read_text(encoding="utf-8", errors="replace").strip()
    if len(content) < 100:
        print(f"   ⏭️  [{idx+1}/{total}] {file.name} — too short, skipping")
        return None

    # Truncate very large single files to avoid timeout
    if len(content) > 40000:
        content = content[:40000]

    print(f"   🔄 [{idx+1}/{total}] {file.name} ({len(content)//1000}k chars)...", flush=True)

    chunk = f"\n📄 FILE: {file.name}\n\n{content}\n"
    user_msg = cfg["compile_prompt"].replace("{{CHUNK}}", chunk)

    try:
        result = _strip_meta(call_llm(skill, user_msg))
    except Exception as e:
        print(f"   ⚠️  [{idx+1}/{total}] error: {type(e).__name__}: {str(e)[:100]} — skipping")
        return None

    if result.strip() and result.strip().upper() not in ("SKIP", "(SKIP)", "EMPTY", "N/A"):
        print(f"   ✅ [{idx+1}/{total}] extracted ({len(result)//1000}k chars)")
        return result.strip()

    print(f"   ⏭️  [{idx+1}/{total}] empty/SKIP result")
    return None


def _write_header(output_path: Path, cfg: dict, n_files: int):
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(f"# {cfg['title']}\n\n")
        f.write(f"> Auto-compiled from {n_files} raw pages\n")
        f.write(f"> Skill: {cfg['skill_path'].parent.name}/{cfg['skill_path'].name}\n")
        f.write(f"> Model: {BEDROCK_MODEL_LABEL}\n\n")
        f.write("---\n\n")


def full_compile(cfg: dict, skill: str, files: list[Path], output_path: Path):
    """Run full compilation.

    Product mode (cfg has a "categorize" fn): group files by category, extract
    each file into `### product` blocks, then run a per-category merge pass that
    builds the `# Category → ## Subcategory → ### Product` tree and dedups
    products that appear on both a landing page and their own detail page.

    Other modes: extract each file and append, writing to disk immediately.
    """
    categorize = cfg.get("categorize")
    merge_global = cfg.get("merge_global")
    _write_header(output_path, cfg, len(files))
    print(f"\n🤖 Compiling with {BEDROCK_MODEL_LABEL}...")

    if merge_global:
        # ── Global facet merge (organization mode) ──
        # Org facts (identity, leadership, awards…) are scattered across pages and
        # duplicated VI/EN, so they can't be grouped by filename. Extract every
        # file into `## facet` blocks, then run ONE merge that builds the global
        # `# Facet → ## subgroup` profile and dedups across languages.
        sections = []
        for i, file in enumerate(files):
            section = _extract_file(cfg, skill, file, i, len(files))
            if section:
                sections.append(section)

        if not sections:
            print("   ⏭️  No organization info extracted from any file.")
        else:
            profile = merge_sections(cfg, skill, sections, max_tokens=32000)
            with open(output_path, "a", encoding="utf-8") as f:
                f.write(profile.strip())
                f.write("\n")

        save_manifest(cfg, files)
        print(f"\n{'='*60}")
        print(f"✅ Full compile done! Output: {output_path}")
        print(f"   📄 Processed: {len(sections)}/{len(files)} files → 1 merged profile")
        print(f"   📄 Size: {output_path.stat().st_size / 1024:.1f} KB")
        return

    if not categorize:
        # ── Legacy per-file append (fallback for modes without grouping) ──
        processed = 0
        for i, file in enumerate(files):
            section = _extract_file(cfg, skill, file, i, len(files))
            if section:
                with open(output_path, "a", encoding="utf-8") as f:
                    f.write(section)
                    f.write("\n\n---\n\n")
                processed += 1
        save_manifest(cfg, files)
        print(f"\n{'='*60}")
        print(f"✅ Full compile done! Output: {output_path}")
        print(f"   📄 Processed: {processed}/{len(files)} files")
        print(f"   📄 Size: {output_path.stat().st_size / 1024:.1f} KB")
        return

    # ── Category-grouped compile + per-category merge (product mode) ──
    # Group files by category, preserving the declared category order.
    groups: dict[str, list[Path]] = {}
    for file in files:
        match = categorize(file.name)
        cat = match[1] if match else "Sản phẩm khác (MSB)"
        groups.setdefault(cat, []).append(file)
    ordered_cats = [c for _, c in PRODUCT_CATEGORIES if c in groups]
    ordered_cats += [c for c in groups if c not in ordered_cats]  # any "khác" last

    processed = 0
    for cat in ordered_cats:
        cat_files = groups[cat]
        print(f"\n📁 Category: {cat} ({len(cat_files)} files)")
        sections = []
        for i, file in enumerate(cat_files):
            section = _extract_file(cfg, skill, file, i, len(cat_files))
            if section:
                sections.append(section)
                processed += 1

        if not sections:
            print(f"   ⏭️  No products extracted for '{cat}', skipping category")
            continue

        if len(sections) == 1:
            # Single source: wrap under the category heading without a merge call.
            tree = f"# {cat}\n\n{sections[0]}"
        else:
            tree = merge_sections(cfg, skill, sections, category=cat)

        with open(output_path, "a", encoding="utf-8") as f:
            f.write(tree.strip())
            f.write("\n\n---\n\n")

    save_manifest(cfg, files)
    print(f"\n{'='*60}")
    print(f"✅ Full compile done! Output: {output_path}")
    print(f"   📄 Processed: {processed}/{len(files)} files across {len(ordered_cats)} categories")
    print(f"   📄 Size: {output_path.stat().st_size / 1024:.1f} KB")


def incremental_compile(cfg: dict, skill: str, files: list[Path], output_path: Path, changes: dict):
    """Run incremental update on existing compiled doc."""
    n_changes = len(changes["added"]) + len(changes["modified"]) + len(changes["removed"])
    print(f"\n📊 Changes detected:")
    print(f"   ➕ Added:    {len(changes['added'])} files")
    print(f"   ✏️  Modified: {len(changes['modified'])} files")
    print(f"   🗑️  Removed:  {len(changes['removed'])} files")

    # If too many changes (>30 files), do full recompile
    if n_changes > 30:
        print(f"\n⚠️  Too many changes ({n_changes}). Running full recompile instead.")
        full_compile(cfg, skill, files, output_path)
        return

    print(f"\n🤖 Incremental update with {BEDROCK_MODEL_LABEL}...")
    updated = incremental_update(cfg, skill, output_path, changes)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(f"# {cfg['title']}\n\n")
        f.write(f"> Auto-compiled from {len(files)} raw pages (incremental update)\n")
        f.write(f"> Skill: {cfg['skill_path'].parent.name}/{cfg['skill_path'].name}\n")
        f.write(f"> Model: {BEDROCK_MODEL_LABEL}\n\n")
        f.write("---\n\n")
        f.write(updated)
        f.write("\n")

    save_manifest(cfg, files)

    print(f"\n{'='*60}")
    print(f"✅ Incremental update done! Output: {output_path}")
    print(f"   📄 Size: {output_path.stat().st_size / 1024:.1f} KB")


def main():
    parser = argparse.ArgumentParser(description="Compile raw crawled data into a knowledge file")
    parser.add_argument("--mode", choices=list(MODE_CONFIGS.keys()), default="product",
                        help="What to compile: 'product' (default) or 'organization'")
    parser.add_argument("--filter", type=str, default=None, help="Filter files by pattern (e.g., 'khach-hang-ca-nhan-the')")
    parser.add_argument("--output", "-o", type=str, default=None, help="Output file path (defaults to the mode's standard path)")
    parser.add_argument("--full", action="store_true", help="Force full recompile (ignore existing compiled file)")
    args = parser.parse_args()

    cfg = MODE_CONFIGS[args.mode]
    output_path = Path(args.output) if args.output else cfg["output"]

    print(f"{'='*60}")
    print(f"  {cfg['label']}")
    print(f"  Mode:     {cfg['name']}")
    print(f"  Raw dir:  {RAW_DIR}")
    print(f"  Output:   {output_path}")
    print(f"  Filter:   {args.filter or cfg['auto_filter_desc']}")
    print(f"{'='*60}")

    # 1. Load skill
    skill = load_skill(cfg)
    print(f"\n📋 Skill loaded: {cfg['skill_path'].parent.name}/{cfg['skill_path'].name}")

    # 2. Get relevant files
    files = get_files(cfg, args.filter)
    print(f"📂 Found {len(files)} {cfg['name']} files")

    if not files:
        print("❌ No matching files found. Check documents/raw/ or adjust filter.")
        return

    for f in files[:10]:
        print(f"   • {f.name}")
    if len(files) > 10:
        print(f"   ... and {len(files)-10} more")

    # 3. Decide: full compile or incremental update
    if args.full or not output_path.exists():
        if not output_path.exists():
            print(f"\n📝 No existing compiled file. Running full compile...")
        else:
            print(f"\n📝 --full flag set. Running full recompile...")
        full_compile(cfg, skill, files, output_path)
    else:
        # Check for changes
        changes = detect_changes(cfg, files)
        n_changes = len(changes["added"]) + len(changes["modified"]) + len(changes["removed"])

        if n_changes == 0:
            print(f"\n✅ No changes detected. Compiled file is up-to-date.")
            return

        incremental_compile(cfg, skill, files, output_path, changes)


if __name__ == "__main__":
    main()
