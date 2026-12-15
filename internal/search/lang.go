package search

import (
	"regexp"
	"strings"
	"unicode"
)

// stripNegativeClauses removes explicit negative exclusion sentences from skill descriptions
// (e.g., "Do NOT use it to ...", "Don't use for ...", "Not for ...") so excluded domains
// do not generate false-positive BM25 matches.
var negClauseRE = regexp.MustCompile(`(?i)(?:^|[.;!\n]\s*)(?:do\s+not\s+use|don't\s+use|not\s+for|never\s+use|do\s+not\s+trigger)\b[^.\n]*`)

func stripNegativeClauses(desc string) string {
	return negClauseRE.ReplaceAllString(desc, " ")
}

// enIntentAliases maps a small set of universal action-intent verbs to their nominal/agentive
// skill-name equivalents so "write X rules" aligns with "creation/author" and "audit X" with "auditor".
var enIntentAliases = map[string][]string{
	"write":     {"write", "author", "creation", "create"},
	"author":    {"author", "creation", "create"},
	"create":    {"create", "creation", "author"},
	"audit":     {"audit", "auditor", "review"},
	"review":    {"review", "audit", "auditor"},
	"debug":     {"debug", "debugging", "troubleshoot"},
	"diagnose":  {"diagnose", "debug", "debugging", "audit"},
	"optimize":  {"optimize", "optimization", "performance"},
	"refactor":  {"refactor", "refactoring"},
	"transcrib": {"transcribe", "transcription"},
	"caption":   {"caption", "subtitle"},
	"subtitle":  {"subtitle", "caption"},
}

// Unicode-aware token matcher supporting English, Arabic, numbers, and technical identifiers.
var tokenRE = regexp.MustCompile(`[\p{L}\p{N}][\p{L}\p{N}_+.#/-]*`)

// stopWords filters high-frequency function words and vague filler words in English and Arabic.
var stopWords = map[string]bool{
	// English function words & generic fillers
	"a": true, "an": true, "the": true, "and": true, "or": true, "but": true, "if": true,
	"in": true, "on": true, "at": true, "to": true, "for": true, "of": true, "with": true,
	"by": true, "from": true, "as": true, "into": true, "onto": true, "about": true, "over": true,
	"after": true, "before": true, "between": true, "through": true, "during": true, "without": true,
	"is": true, "are": true, "was": true, "were": true, "be": true, "been": true, "being": true,
	"am": true, "do": true, "does": true, "did": true, "done": true, "have": true, "has": true, "had": true,
	"will": true, "would": true, "shall": true, "should": true, "can": true, "could": true, "may": true, "might": true, "must": true,
	"i": true, "me": true, "my": true, "we": true, "us": true, "our": true, "you": true, "your": true,
	"he": true, "him": true, "his": true, "she": true, "her": true, "it": true, "its": true, "they": true, "them": true, "their": true,
	"this": true, "that": true, "these": true, "those": true, "here": true, "there": true,
	"what": true, "which": true, "who": true, "whom": true, "whose": true, "where": true, "when": true, "why": true, "how": true,
	"all": true, "any": true, "both": true, "each": true, "few": true, "more": true, "most": true,
	"other": true, "some": true, "such": true, "no": true, "nor": true, "not": true, "only": true,
	"own": true, "same": true, "so": true, "than": true, "too": true, "very": true, "just": true,
	"also": true, "now": true, "then": true, "still": true, "already": true, "yet": true,
	"make": true, "made": true, "fix": true, "help": true, "please": true, "thanks": true, "thank": true,
	"thing": true, "things": true, "stuff": true, "something": true, "anything": true, "everything": true, "nothing": true,
	"better": true, "best": true, "good": true, "great": true, "nice": true, "well": true, "cleaner": true, "clean": true,
	"improve": true, "check": true, "handle": true, "usual": true, "quickly": true, "quick": true, "fast": true,
	"simple": true, "easy": true, "basic": true, "bit": true, "little": true, "lot": true, "really": true,
	"want": true, "need": true, "like": true, "give": true, "get": true, "got": true, "show": true,
	"tell": true, "use": true, "using": true, "used": true, "work": true, "working": true,
	"set": true, "setup": true, "run": true, "start": true,
	"new": true, "old": true, "current": true, "existing": true, "local": true, "one": true, "two": true,
	"against": true, "using-the": true, "via": true, "per": true, "etc": true, "explain": true,

	// Arabic function words & generic fillers (post-normalization)
	"في": true, "من": true, "الي": true, "علي": true, "عن": true, "مع": true, "بين": true, "حول": true,
	"عند": true, "بعد": true, "قبل": true, "حتي": true, "منذ": true, "خلال": true, "عبر": true, "داخل": true,
	"خارج": true, "فوق": true, "تحت": true, "امام": true, "خلف": true, "نحو": true, "نفس": true, "مثل": true,
	"و": true, "او": true, "ام": true, "ثم": true, "بل": true, "لكن": true, "ان": true, "انها": true, "انه": true,
	"هذا": true, "هذه": true, "ذلك": true, "تلك": true, "هؤلاء": true, "اولئك": true, "هنا": true, "هناك": true,
	"الذي": true, "التي": true, "الذين": true, "اللاتي": true, "اللي": true, "اليي": true,
	"هو": true, "هي": true, "هم": true, "هن": true, "انا": true, "نحن": true, "انت": true, "انتم": true,
	"ما": true, "ماذا": true, "كيف": true, "لماذا": true, "ليش": true, "كم": true, "هل": true, "اين": true, "وين": true, "متي": true,
	"لا": true, "لم": true, "لن": true, "ليس": true, "ليست": true, "غير": true, "بدون": true, "دون": true, "بلا": true,
	"كل": true, "بعض": true, "جميع": true, "اي": true, "ايه": true, "اكثر": true, "اقل": true, "جدا": true, "فقط": true,
	"اريد": true, "ابي": true, "ابغي": true, "ودي": true, "ممكن": true, "لو": true, "سمح": true, "سمحت": true, "فضلك": true,
	"ساعد": true, "ساعدني": true, "مساعده": true, "اعطني": true, "عطني": true, "اقترح": true, "اشرح": true, "اكتب": true,
	"حسن": true, "طور": true, "ضبط": true, "ضبطه": true, "سوي": true, "سو": true, "افعل": true, "اعمل": true, "اجعل": true, "خل": true,
	"شي": true, "شيء": true, "شوي": true, "شويه": true, "افضل": true, "احسن": true, "مناسب": true, "مناسبه": true,
	"بسيط": true, "بسيطه": true, "سريع": true, "سريعه": true, "جديد": true, "جديده": true, "حالي": true, "حاليه": true,
	"عمل": true, "مهمه": true, "طريقه": true, "شكل": true, "بشكل": true, "لكي": true, "اجل": true, "يمكن": true, "تستطيع": true,
	"تشوف": true, "تشوفه": true, "شوف": true, "لي": true, "لك": true, "له": true, "لها": true, "لهم": true, "فيه": true, "فيها": true,
	"منه": true, "منها": true, "عليه": true, "عليها": true, "به": true, "بها": true, "كان": true, "يكون": true, "تكون": true,
	"تطبيق": true, "برنامج": true, "مشروع": true, "ملف": true, "ملفاتي": true, "كود": true, "استخدام": true, "باستخدام": true,
	"تجهيز": true, "اعداد": true, "اجراء": true, "كتابه": true, "اتباع": true, "اضبط": true, "اضافه": true,
	"اصلاح": true, "اصلح": true, "معالجه": true,
}

// protectedEnStems are technical tokens that must not be stripped by light suffix stemming.
var protectedEnStems = map[string]bool{
	"css": true, "js": true, "ts": true, "ios": true, "aws": true, "gcs": true, "tls": true,
	"lufs": true, "adr": true, "srt": true, "vtt": true, "api": true, "sql": true, "sdk": true,
	"mcp": true, "cli": true, "anr": true, "jni": true, "pbr": true, "hdr": true, "sdr": true,
	"vfx": true, "nle": true, "uv": true, "uvs": true, "r8": true, "dex": true, "lcp": true,
	"a11y": true, "tdd": true, "e2e": true, "bgm": true, "sfx": true, "tts": true, "stt": true,
	"asr": true, "wav": true, "mp4": true, "mp3": true, "mov": true, "mkv": true, "fbx": true,
	"gltf": true, "glb": true, "ktx2": true, "glsl": true, "wgsl": true, "fps": true, "spa": true,
	"ssr": true, "ssrf": true, "bola": true, "rbac": true, "iam": true, "dag": true, "dbt": true,
	"sqlx": true, "gwas": true, "eqtl": true, "pli": true, "loeuf": true, "smiles": true,
	"threejs": true, "nodejs": true, "nextjs": true, "reactjs": true, "drei": true,
	"cycles": true, "eevee": true, "bones": true, "passes": true, "series": true, "status": true,
	"focus": true, "canvas": true, "lens": true, "news": true, "atlas": true, "basics": true,
	"metrics": true, "graphics": true, "physics": true, "genomics": true, "semantics": true,
	"analysis": true, "synthesis": true, "hypothesis": true, "axis": true, "basis": true,
	"redis": true, "postgres": true, "kubernetes": true, "devops": true, "devtools": true,
	"samesite": true, "firebase": true, "firestore": true, "database": true, "codebase": true,
	"access": true, "process": true, "address": true, "compress": true, "express": true,
	"progress": true, "harness": true, "loudness": true, "roughness": true, "headless": true,
	"lossless": true, "less": true, "class": true, "pass": true, "mass": true, "cross": true,
}

// arabicPhraseGlossary maps normalized 2-word Arabic technical phrases to domain English concepts.
// Built strictly from general technical domain terminology across software, media, 3D, mobile, cloud, and science.
var arabicPhraseGlossary = map[string][]string{
	// Software & API
	"نقاط نهايه":    {"api", "rest", "endpoint"},
	"واجهه برمجيه":  {"api", "rest", "endpoint"},
	"واجهات برمجه":  {"api", "rest", "endpoint"},
	"واجهات برمجيه": {"api", "rest", "endpoint"},
	"ترقيم صفح":     {"pagination", "cursor"},
	"ترقيم صفحات":   {"pagination", "cursor"},
	"منع تكرار":     {"idempotency"},
	"اعاده محاوله":  {"retry", "idempotency"},
	"اعاده ارسال":   {"idempotency", "retry"},
	"ملف تسليم":     {"handoff", "continuation", "session"},
	"استكمال عمل":   {"handoff", "continuation", "resume"},
	"استكمال جلسه":  {"handoff", "continuation", "session"},
	"تسليم جلسه":    {"handoff", "continuation", "session"},
	"اعاده هيكله":   {"safe", "refactor"},
	"اثر تغيير":     {"change", "impact"},
	"بدايه نهايه":   {"e2e", "testing"},
	"موجه اختبار":   {"tdd", "workflow"},
	"موجه اختبارات": {"tdd", "workflow"},
	"مراجعه امنيه":  {"security", "review"},
	"فحص ثغرات":     {"security", "vulnerability"},
	"تقييم امان":    {"security", "testing"},
	"تصعيد صلاحيات": {"privilege", "escalation"},
	"قواعد امان":    {"security", "rules", "firestore"},
	"قاعده بيانات":  {"database"},
	"قواعد بيانات":  {"database"},
	"خيط رئيسي":     {"anr", "main", "thread"},
	"عدم استجابه":   {"anr", "freeze"},
	"بنيه نظيفه":    {"clean", "architecture"},
	"روابط عميقه":   {"intent", "deep", "link"},
	"تسرب ذاكره":    {"memory", "leak", "heap"},
	"استهلاك ذاكره": {"memory", "leak", "heap"},
	"عنصر مرئي":     {"lcp", "largest", "contentful", "paint"},
	"سرعه تحميل":    {"lcp", "performance"},
	"امكانيه وصول":  {"a11y", "accessibility"},
	"تباين الوان":   {"a11y", "contrast"},
	"لوحه مفاتيح":   {"a11y", "keyboard"},
	"موقع ويب":      {"web", "hosting", "site"},
	"مطور جوجل":     {"developer", "knowledge"},
	"موارد سحابيه":  {"cloud", "gcp"},
	"ذكاء اصطناعي":  {"ai", "voice"},

	// Media, Video, Audio & 3D
	"تصحيح الوان":    {"color", "grading"},
	"تدرج لوني":      {"color", "grading"},
	"مؤثرات صوتيه":   {"sound", "effects", "foley"},
	"خلفيه موسيقيه":  {"bgm", "music", "sound", "design"},
	"موسيقي تصويريه": {"music", "scoring", "supervision"},
	"معادل صوت":      {"eq", "mixing", "mastering"},
	"مستوي جهاره":    {"lufs", "loudness"},
	"مستوي صوت":      {"loudness", "lufs", "audio", "ffmpeg"},
	"ازاله صمت":      {"silence", "removal", "ffmpeg"},
	"حذف صمت":        {"silence", "removal", "ffmpeg"},
	"احذف صمت":       {"silence", "removal", "ffmpeg"},
	"مزامنه شفاه":    {"lip", "sync", "adr", "dialogue"},
	"تحرير حوار":     {"dialogue", "editing", "adr"},
	"تعليق صوتي":     {"text-to-speech", "voiceover", "tts"},
	"تحويل نص":       {"text-to-speech", "tts"},
	"عزل صوت":        {"voice", "isolator", "vocals"},
	"ضوضاء خلفيه":    {"noise", "isolator", "voice"},
	"تفريغ كلام":     {"transcription", "transcribe", "speech"},
	"ترجمه نصيه":     {"subtitle", "srt", "caption"},
	"ملف ترجمه":      {"subtitle", "srt", "webvtt"},
	"مواصفات تسليم":  {"qc", "delivery", "validation"},
	"جوده تسليم":     {"qc", "delivery", "validation"},
	"نجاح فشل":       {"pass", "fail", "qc"},
	"قبول رفض":       {"pass", "fail", "qc"},
	"معدل عينات":     {"sample", "rate", "ffprobe", "media", "analysis"},
	"عدد قنوات":      {"channel", "count", "ffprobe", "media", "analysis"},
	"قص مشاهد":       {"scene", "cut", "media", "analysis"},
	"خط زمني":        {"timeline", "nle", "premiere", "resolve"},
	"رسوم متحركه":    {"motion", "graphics", "animation"},
	"ثلاثي ابعاد":    {"3d", "blender", "threejs"},
	"مصادر ضوء":      {"lighting", "light"},
	"مؤثرات بصريه":   {"vfx", "compositing"},
	"تركيب بصري":     {"vfx", "compositing"},
	"دبلجه تكميليه":  {"adr", "dialogue"},
	"تغيير صوت":      {"voice", "changer"},
	"نسخ صوتي":       {"transcription", "transcribe"},

	// Science & Biomedical
	"تجارب سريريه":    {"clinical", "trials"},
	"معايير اهليه":    {"eligibility", "clinical", "trials"},
	"ابحاث طبيه":      {"pubmed", "literature", "medical"},
	"اوراق علميه":     {"literature", "paper", "scientific"},
	"متغيرات جينيه":   {"variant", "genomic", "clinvar"},
	"بنيه بروتين":     {"protein", "structure", "alphafold", "pdb"},
	"تسلسل بروتين":    {"protein", "sequence", "uniprot"},
	"مركبات كيميائيه": {"compound", "chemical", "pubchem", "chembl"},
}

// arabicWordGlossary maps single normalized Arabic technical words to general English domain terms.
// Non-technical everyday Arabic words are intentionally excluded so out-of-domain Arabic queries abstain.
var arabicWordGlossary = map[string][]string{
	// Software & Architecture
	"واجهه":     {"api", "interface"},
	"واجهات":    {"api", "endpoints"},
	"نهايه":     {"endpoint"},
	"نقاط":      {"endpoints"},
	"طلبات":     {"orders", "requests"},
	"ترقيم":     {"pagination"},
	"مؤشر":      {"cursor"},
	"تكرار":     {"idempotency"},
	"صمم":       {"design"},
	"تصميم":     {"design"},
	"معماريه":   {"architecture"},
	"بنيه":      {"architecture"},
	"وحدات":     {"module", "multi-module"},
	"نطاق":      {"domain"},
	"بيانات":    {"data"},
	"عرض":       {"presentation"},
	"مستودع":    {"repository"},
	"طبقه":      {"layer"},
	"تسليم":     {"handoff", "delivery"},
	"استكمال":   {"continuation", "resume", "handoff"},
	"جلسه":      {"session"},
	"وكيل":      {"agent"},
	"عوائق":     {"blockers"},
	"قرارات":    {"decisions"},
	"هدف":       {"goal"},
	"هيكله":     {"refactor"},
	"سلوك":      {"behavior"},
	"توافق":     {"compatibility"},
	"تغيير":     {"change"},
	"تغييرات":   {"change"},
	"اثر":       {"impact"},
	"اختبار":    {"test", "testing"},
	"اختبارات":  {"testing", "tests"},
	"متصفح":     {"browser"},
	"رحله":      {"journey", "e2e"},
	"امان":      {"security"},
	"امنيه":     {"security"},
	"ثغره":      {"vulnerability"},
	"ثغرات":     {"vulnerability", "vulnerabilities"},
	"تدقيق":     {"audit"},
	"مراجعه":    {"review"},
	"مصادقه":    {"authentication", "auth"},
	"تفويض":     {"authorization", "auth"},
	"تشفير":     {"cryptography", "encryption"},
	"حقن":       {"injection"},
	"استعلام":   {"query"},
	"استعلامات": {"query", "queries"},
	"وصول":      {"access"},
	"تحكم":      {"control"},
	"تسرب":      {"leak"},
	"تسريب":     {"leak"},
	"ذاكره":     {"memory", "heap"},
	"تصحيح":     {"debug", "debugging"},
	"تباين":     {"contrast"},
	"اداء":      {"performance"},
	"تحميل":     {"load", "loading"},
	"مرئي":      {"visual", "paint"},
	"نشر":       {"deploy", "hosting"},
	"استضافه":   {"hosting"},
	"سحابه":     {"cloud"},
	"سحابيه":    {"cloud"},
	"محلي":      {"local"},
	"محليا":     {"local"},
	"فايرستور":  {"firestore"},
	"فايربيز":   {"firebase"},
	"جافاسكربت": {"javascript"},
	"نود":       {"nodejs"},
	"بايثون":    {"python"},
	"تصدير":     {"export"},
	"تحليل":     {"analysis", "analyze"},
	"تطوير":     {"development"},
	"نماذج":     {"models"},
	"تحويلات":   {"transformations"},

	// Android & Mobile
	"اندرويد":  {"android"},
	"كوتلن":    {"kotlin"},
	"تجمد":     {"anr", "freeze"},
	"بطء":      {"slow", "jank", "freeze"},
	"استجابه":  {"anr", "responsiveness"},
	"اذون":     {"permissions"},
	"اذونات":   {"permissions"},
	"صلاحيه":   {"permission", "privilege"},
	"صلاحيات":  {"permissions", "privileges"},
	"نوايا":    {"intent", "intents"},
	"روابط":    {"links", "intents"},
	"عميقه":    {"deep"},
	"مكونات":   {"components"},
	"مكشوفه":   {"exported", "exposed"},
	"قوائم":    {"list", "lazy"},
	"نقر":      {"click"},
	"شاشه":     {"screen", "ui"},
	"انشاء":    {"create", "creation"},
	"تحصين":    {"harden", "creation", "rules"},
	"حذف":      {"remove", "removal", "cut"},
	"احذف":     {"remove", "removal", "cut"},
	"تعديل":    {"edit", "adjust"},
	"تحسين":    {"optimize", "performance"},
	"محاكاه":   {"e2e", "browser", "test"},
	"توقيع":    {"signature"},
	"صفحه":     {"page", "web"},
	"صفحات":    {"pagination", "page"},
	"اخطاء":    {"errors", "error"},
	"قواعد":    {"rules"},
	"خيط":      {"thread"},
	"رئيسي":    {"main"},
	"فيديو":    {"video"},
	"مقطع":     {"video", "clip", "ffmpeg"},
	"لقطات":    {"footage", "shots"},
	"قص":       {"cut", "trim", "ffmpeg"},
	"ضغط":      {"compression", "compress"},
	"مقاس":     {"resize", "reframe", "ffmpeg"},
	"صمت":      {"silence", "ffmpeg"},
	"صوت":      {"audio", "voice"},
	"صوتي":     {"audio", "voice"},
	"صوتيه":    {"audio", "sound"},
	"معادل":    {"eq"},
	"جهاره":    {"lufs", "loudness"},
	"مزج":      {"mixing"},
	"ماسترينغ": {"mastering"},
	"بودكاست":  {"podcast"},
	"فيلم":     {"film"},
	"حوار":     {"dialogue"},
	"اعلان":    {"ad", "promo"},
	"اعلاني":   {"ad", "commercial"},
	"تشويقي":   {"trailer"},
	"مونتاج":   {"montage", "editing"},
	"ايقاع":    {"pacing", "montage"},
	"تسلسل":    {"sequencing", "sequence"},
	"الوان":    {"color"},
	"لوني":     {"color", "grading"},
	"سينمائي":  {"cinematic"},
	"دبلجه":    {"dubbing", "adr"},
	"تفريغ":    {"transcription", "transcribe"},
	"كلام":     {"speech"},
	"توقيت":    {"timestamp"},
	"توقيتات":  {"timestamp", "timestamped"},
	"ترجمه":    {"subtitle", "translation"},
	"ترجمات":   {"subtitles", "captions"},
	"حرق":      {"burn-in", "burn"},
	"مؤثرات":   {"effects", "sfx"},
	"موسيقي":   {"music", "bgm"},
	"موسيقيه":  {"music", "bgm"},
	"ضوضاء":    {"noise"},
	"عزل":      {"isolate", "isolator"},
	"بشري":     {"vocals", "voice"},
	"تسجيل":    {"recording"},
	"تعليق":    {"voiceover"},
	"ترميز":    {"codec", "encoding"},
	"عينات":    {"sample"},
	"قنوات":    {"channel", "channels"},
	"مشاهد":    {"scene", "scenes"},
	"مشهد":     {"scene"},
	"مواصفات":  {"specification", "spec"},
	"فحص":      {"inspect", "check"},
	"تحقق":     {"validate", "verify"},
	"مطابقه":   {"compliance", "validate"},
	"حكم":      {"pass", "fail", "qc"},
	"نجاح":     {"pass"},
	"فشل":      {"fail"},
	"بلندر":    {"blender"},
	"اضاءه":    {"lighting"},
	"ظلال":     {"shadow", "shadows"},
	"ضوء":      {"light", "lighting"},
	"كاميرا":   {"camera", "cameras"},
	"خامات":    {"materials"},
	"رندر":     {"render", "rendering"},
	"تفاعلي":   {"interactive"},
	"متزامنه":  {"synced", "timed"},
	"توليد":    {"generate"},

	// Science & Biomedical
	"سريريه": {"clinical"},
	"تجارب":  {"trials"},
	"مرض":    {"disease"},
	"دواء":   {"drug"},
	"ادويه":  {"drugs"},
	"اهليه":  {"eligibility"},
	"بروتين": {"protein"},
	"جين":    {"gene"},
	"جينات":  {"genes"},
	"طفرات":  {"variants"},
	"ابحاث":  {"literature", "papers"},
	"ملخصات": {"abstracts"},
	"طبيه":   {"medical", "pubmed"},
	"كيمياء": {"chemistry"},
	"ويب":    {"web"},
	"سرعه":   {"speed", "performance"},
	"تسريع":  {"speed", "optimize"},
}

func isArabicRune(r rune) bool {
	return (r >= 0x0600 && r <= 0x06FF) || (r >= 0x0750 && r <= 0x077F) || (r >= 0x08A0 && r <= 0x08FF)
}

func containsArabic(s string) bool {
	for _, r := range s {
		if isArabicRune(r) {
			return true
		}
	}
	return false
}

// normalizeArabic performs standard Arabic orthographic normalization and light morphological stemming.
func normalizeArabic(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		// Strip tashkeel (diacritics) and tatweel
		if (r >= 0x064B && r <= 0x065F) || r == 0x0670 || r == 0x0640 {
			continue
		}
		switch r {
		case 'أ', 'إ', 'آ', 'ٱ':
			r = 'ا'
		case 'ى':
			r = 'ي'
		case 'ة':
			r = 'ه'
		case 'ؤ':
			r = 'و'
		case 'ئ':
			r = 'ي'
		}
		b.WriteRune(r)
	}
	res := b.String()
	// Strip common compound prefixes while keeping minimum 3-rune stem
	runes := []rune(res)
	prefixes := []string{"وال", "بال", "كال", "فال", "لل", "ال"}
	for _, p := range prefixes {
		pr := []rune(p)
		if len(runes) >= len(pr)+3 && strings.HasPrefix(res, p) {
			res = string(runes[len(pr):])
			runes = []rune(res)
			break
		}
	}
	// Strip single-letter proclitics و / ب / ل / ف if the unprefixed stem is known or stopword
	if len(runes) >= 4 {
		first := runes[0]
		if first == 'و' || first == 'ب' || first == 'ل' || first == 'ف' {
			stem := string(runes[1:])
			if _, ok := arabicWordGlossary[stem]; ok || stopWords[stem] {
				res = stem
				runes = []rune(res)
			} else if strings.HasPrefix(stem, "ال") && len([]rune(stem)) >= 5 {
				stem2 := string([]rune(stem)[2:])
				res = stem2
				runes = []rune(res)
			}
		}
	}
	// Light possessive suffix stripping (ها / هم / ه / ك) when stem exists in glossary or stopwords
	if _, ok := arabicWordGlossary[res]; !ok && !stopWords[res] && len(runes) >= 5 {
		for _, suf := range []string{"ها", "هم", "نا", "ه", "ك"} {
			sr := []rune(suf)
			if len(runes) >= len(sr)+3 && strings.HasSuffix(res, suf) {
				stem := string(runes[:len(runes)-len(sr)])
				if _, hit := arabicWordGlossary[stem]; hit || stopWords[stem] {
					res = stem
					break
				}
			}
		}
	}
	return res
}

// stemEnglish applies conservative English suffix normalization while preserving technical terms.
func stemEnglish(tok string) string {
	if len(tok) < 4 || protectedEnStems[tok] || containsArabic(tok) {
		return tok
	}
	// Skip tokens with digits or punctuation (versions, flags, C++, etc.)
	for _, r := range tok {
		if !unicode.IsLetter(r) {
			return tok
		}
	}
	if strings.HasSuffix(tok, "ies") && len(tok) >= 5 {
		return tok[:len(tok)-3] + "y"
	}
	if strings.HasSuffix(tok, "ing") && len(tok) >= 6 {
		base := tok[:len(tok)-3]
		if len(base) >= 3 && base[len(base)-1] == base[len(base)-2] {
			base = base[:len(base)-1]
		}
		return base
	}
	if strings.HasSuffix(tok, "ed") && len(tok) >= 5 {
		base := tok[:len(tok)-2]
		if len(base) >= 3 && base[len(base)-1] == base[len(base)-2] {
			base = base[:len(base)-1]
		}
		return base
	}
	if strings.HasSuffix(tok, "es") && len(tok) >= 5 {
		if strings.HasSuffix(tok, "ches") || strings.HasSuffix(tok, "shes") ||
			strings.HasSuffix(tok, "xes") || strings.HasSuffix(tok, "zes") ||
			strings.HasSuffix(tok, "sses") {
			return tok[:len(tok)-2]
		}
	}
	if strings.HasSuffix(tok, "s") && !strings.HasSuffix(tok, "ss") && !strings.HasSuffix(tok, "us") && !strings.HasSuffix(tok, "is") && len(tok) >= 4 {
		return tok[:len(tok)-1]
	}
	return tok
}

// normalizeToken normalizes a single raw token and emits its canonical indexable form(s).
func normalizeToken(raw string) []string {
	t := strings.ToLower(strings.TrimSpace(raw))
	t = strings.Trim(t, "._-/#")
	if t == "" {
		return nil
	}
	if containsArabic(t) {
		norm := normalizeArabic(t)
		if norm == "" {
			return nil
		}
		return []string{norm}
	}
	out := make([]string, 0, 4)
	seen := map[string]bool{}
	add := func(s string) {
		if s != "" && !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}

	// Handle dot-joined JS ecosystem terms like three.js -> threejs, node.js -> nodejs, next.js -> nextjs
	if strings.HasSuffix(t, ".js") && len(t) > 3 {
		compact := strings.TrimSuffix(t, ".js") + "js"
		add(compact)
		add(strings.TrimSuffix(t, ".js"))
	}

	// Split hyphen/slash/underscore/dot compounds while keeping original
	if strings.ContainsAny(t, "-/_.") {
		add(t)
		parts := strings.FieldsFunc(t, func(r rune) bool {
			return r == '-' || r == '/' || r == '_' || r == '.'
		})
		for _, p := range parts {
			if len(p) >= 2 {
				add(stemEnglish(p))
			}
		}
	} else {
		add(stemEnglish(t))
	}
	return out
}

// tokenizeDoc tokenizes document text (Name, Description, Body) into normalized index terms.
func tokenizeDoc(text string) []string {
	raw := tokenRE.FindAllString(strings.ToLower(text), -1)
	out := make([]string, 0, len(raw))
	for _, r := range raw {
		for _, tok := range normalizeToken(r) {
			if stopWords[tok] {
				continue
			}
			out = append(out, tok)
		}
	}
	return out
}

type queryTerm struct {
	term    string
	origin  string
	isAlias bool
}

// queryConcept represents one informative user intent unit (either an English token,
// an Arabic token + optional bilingual English expansions, or a 2-word Arabic technical phrase).
type queryConcept struct {
	source string
	terms  []string    // normalized candidate index terms; matching ANY term satisfies this concept
	qterms []queryTerm // structured terms distinguishing exact tokens from enIntentAliases expansions
}

// analyzeQuery extracts informative query concepts, handling Unicode, Arabic phrases,
// bilingual domain expansion, English light stemming, and EN/AR stopword removal.
func analyzeQuery(query string) []queryConcept {
	raw := tokenRE.FindAllString(strings.ToLower(query), -1)
	if len(raw) == 0 {
		return nil
	}

	// Pre-normalize each raw token position so we can detect 2-word Arabic technical phrases.
	type posTok struct {
		raw      string
		isArabic bool
		arNorm   string
		enNorms  []string
	}
	seq := make([]posTok, 0, len(raw))
	for _, r := range raw {
		if containsArabic(r) {
			n := normalizeArabic(r)
			if n != "" {
				seq = append(seq, posTok{raw: r, isArabic: true, arNorm: n})
			}
		} else {
			norms := normalizeToken(r)
			if len(norms) > 0 {
				seq = append(seq, posTok{raw: r, isArabic: false, enNorms: norms})
			}
		}
	}

	concepts := make([]queryConcept, 0, len(seq))
	used := make([]bool, len(seq))

	// Pass 1: Match 2-word Arabic technical phrases (e.g., "قواعد امان", "تصحيح الوان", "ملف تسليم")
	for i := 0; i+1 < len(seq); i++ {
		if !seq[i].isArabic || !seq[i+1].isArabic {
			continue
		}
		// Try exact pair and also pair skipping one stopword? Adjacent pair first.
		pair := seq[i].arNorm + " " + seq[i+1].arNorm
		if expansions, ok := arabicPhraseGlossary[pair]; ok {
			terms := make([]string, 0, len(expansions)+2)
			seen := map[string]bool{}
			addT := func(s string) {
				if s != "" && !seen[s] {
					seen[s] = true
					terms = append(terms, s)
				}
			}
			addT(seq[i].arNorm)
			addT(seq[i+1].arNorm)
			for _, e := range expansions {
				for _, nt := range normalizeToken(e) {
					if !stopWords[nt] {
						addT(nt)
					}
				}
			}
			// Emit each expanded English concept term cleanly so multi-word technical phrases
			// contribute each distinct English keyword (e.g. "color" AND "grading") to BM25F.
			for _, e := range expansions {
				eTerms := []string{}
				for _, nt := range normalizeToken(e) {
					if !stopWords[nt] {
						eTerms = append(eTerms, nt)
					}
				}
				if len(eTerms) > 0 {
					concepts = append(concepts, queryConcept{source: pair, terms: eTerms})
				}
			}
			used[i] = true
			used[i+1] = true
			i++
		}
	}

	// Pass 2: Process remaining individual tokens (Arabic & English)
	for i, pt := range seq {
		if used[i] {
			continue
		}
		if pt.isArabic {
			if stopWords[pt.arNorm] {
				continue
			}
			if expansions, ok := arabicWordGlossary[pt.arNorm]; ok {
				// Use canonical English domain terms ONLY when an Arabic term maps to our glossary
				// to avoid df=1 IDF bias toward the single skill containing Arabic text in SKILL.md.
				terms := make([]string, 0, len(expansions))
				seen := map[string]bool{}
				for _, e := range expansions {
					for _, nt := range normalizeToken(e) {
						if !stopWords[nt] && !seen[nt] {
							seen[nt] = true
							terms = append(terms, nt)
						}
					}
				}
				if len(terms) > 0 {
					concepts = append(concepts, queryConcept{source: pt.arNorm, terms: terms})
				}
			} else {
				// Keep unmatched Arabic content word so out-of-domain Arabic queries properly penalize coverage & abstain!
				concepts = append(concepts, queryConcept{source: pt.arNorm, terms: []string{pt.arNorm}})
			}
			continue
		}

		// English / technical token
		kept := make([]string, 0, len(pt.enNorms)+4)
		qkept := make([]queryTerm, 0, len(pt.enNorms)+4)
		seen := map[string]bool{}
		for _, nt := range pt.enNorms {
			if !stopWords[nt] && len(nt) >= 2 && !seen[nt] {
				seen[nt] = true
				kept = append(kept, nt)
				qkept = append(qkept, queryTerm{term: nt, origin: nt, isAlias: false})
				if aliases, ok := enIntentAliases[nt]; ok {
					for _, al := range aliases {
						for _, ant := range normalizeToken(al) {
							if !stopWords[ant] && !seen[ant] {
								seen[ant] = true
								kept = append(kept, ant)
								qkept = append(qkept, queryTerm{term: ant, origin: nt, isAlias: true})
							}
						}
					}
				}
			}
		}
		if len(kept) == 0 {
			continue
		}
		concepts = append(concepts, queryConcept{source: pt.raw, terms: kept, qterms: qkept})
	}

	return concepts
}
