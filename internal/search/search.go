package search

import (
	"crypto/sha256"
	"encoding/hex"
	"math"
	"sort"
	"strings"
	"unicode/utf8"

	"github.com/tqagxtqagx-sys/skillrouter/internal/catalog"
)

type Candidate struct {
	Name        string  `json:"name"`
	Description string  `json:"description"`
	Score       float64 `json:"score"`
	Lexical     float64 `json:"lexical_score,omitempty"`
	Semantic    float64 `json:"semantic_score,omitempty"`
}

type Embedder interface {
	Embed(texts []string) ([][]float64, error)
	ID() string
}

// VectorCache persists skill embedding vectors keyed by (embedding_id, content_sha256).
type VectorCache interface {
	Load(embeddingID string) (map[string][]float64, error)
	Save(embeddingID string, vectors map[string][]float64) error
}

type Index struct {
	snapshot      *catalog.Snapshot
	docs          []doc
	df            map[string]int
	avgLen        float64
	avgHeadLen    float64
	embedder      Embedder
	vectors       map[string][]float64
	semanticOK    bool
	embeddingID   string
	semanticError string
	cacheHits     int
	cacheMisses   int
	cacheError    string
}

type doc struct {
	name         string
	nameTermList []string // ordered non-stopword tokens from skill name (for bigram matching)
	nameTerms    map[string]bool
	headTerms    map[string]float64 // Name + Description (high-signal metadata)
	allTerms     map[string]float64 // Name + Description + Body
	headLength   float64
	length       float64
}

func New(snapshot *catalog.Snapshot, embedder Embedder) (*Index, error) {
	return NewWithCache(snapshot, embedder, nil)
}

func NewWithCache(snapshot *catalog.Snapshot, embedder Embedder, cache VectorCache) (*Index, error) {
	i := &Index{snapshot: snapshot, df: map[string]int{}, embedder: embedder, vectors: map[string][]float64{}}
	totalLen := 0.0
	totalHeadLen := 0.0
	for _, name := range snapshot.Names {
		s := snapshot.Skills[name]
		d := buildDoc(s)
		seen := map[string]bool{}
		for term := range d.allTerms {
			if !seen[term] {
				i.df[term]++
				seen[term] = true
			}
		}
		totalLen += d.length
		totalHeadLen += d.headLength
		i.docs = append(i.docs, d)
	}
	if len(i.docs) > 0 {
		i.avgLen = math.Max(totalLen/float64(len(i.docs)), 1)
		i.avgHeadLen = math.Max(totalHeadLen/float64(len(i.docs)), 1)
	} else {
		i.avgLen = 1
		i.avgHeadLen = 1
	}

	if embedder != nil && len(snapshot.Names) > 0 {
		i.loadOrComputeEmbeddings(snapshot, embedder, cache)
	}
	return i, nil
}

func (i *Index) loadOrComputeEmbeddings(snapshot *catalog.Snapshot, embedder Embedder, cache VectorCache) {
	embID := embedder.ID()
	var cached map[string][]float64
	if cache != nil {
		loaded, err := cache.Load(embID)
		if err != nil {
			i.cacheError = err.Error()
		} else {
			cached = loaded
		}
	}

	type skillEmbItem struct {
		name string
		hash string
		text string
	}
	items := make([]skillEmbItem, 0, len(snapshot.Names))
	var missItems []skillEmbItem
	var missTexts []string
	cachedDim := 0

	for _, name := range snapshot.Names {
		s := snapshot.Skills[name]
		body := truncateUTF8Bytes(s.Body, 12000)
		text := s.Name + "\n" + s.Description + "\n" + body
		hash := skillEmbeddingHash(s, text)
		item := skillEmbItem{name: name, hash: hash, text: text}
		items = append(items, item)

		if vec, ok := cached[hash]; ok && validEmbeddingVector(vec) && (cachedDim == 0 || len(vec) == cachedDim) {
			if cachedDim == 0 {
				cachedDim = len(vec)
			}
			i.vectors[name] = vec
			i.cacheHits++
		} else {
			missItems = append(missItems, item)
			missTexts = append(missTexts, text)
			i.cacheMisses++
		}
	}

	if len(missTexts) == 0 {
		i.semanticOK = true
		i.embeddingID = embID
		return
	}

	vectors, err := embedder.Embed(missTexts)
	if err != nil {
		i.vectors = map[string][]float64{}
		i.semanticError = err.Error()
		return
	}
	if len(vectors) != len(missItems) {
		i.vectors = map[string][]float64{}
		i.semanticError = "embedding count mismatch"
		return
	}

	newDim := 0
	for idx, vec := range vectors {
		if !validEmbeddingVector(vec) {
			i.vectors = map[string][]float64{}
			i.semanticError = "embedding endpoint returned invalid vector"
			return
		}
		if newDim == 0 {
			newDim = len(vec)
		} else if len(vec) != newDim {
			i.vectors = map[string][]float64{}
			i.semanticError = "embedding endpoint returned inconsistent vector dimensions"
			return
		}
		i.vectors[missItems[idx].name] = vec
	}

	// If cached vectors had a different dimension than freshly returned vectors
	// (e.g. model updated to new dimension under same ID), rebuild all skills cleanly.
	if cachedDim > 0 && newDim > 0 && cachedDim != newDim {
		allTexts := make([]string, len(items))
		for idx, it := range items {
			allTexts[idx] = it.text
		}
		rebuilt, rerr := embedder.Embed(allTexts)
		if rerr != nil || len(rebuilt) != len(items) {
			i.vectors = map[string][]float64{}
			if rerr != nil {
				i.semanticError = rerr.Error()
			} else {
				i.semanticError = "embedding count mismatch during dimension rebuild"
			}
			return
		}
		i.vectors = make(map[string][]float64, len(items))
		for idx, vec := range rebuilt {
			if !validEmbeddingVector(vec) {
				i.vectors = map[string][]float64{}
				i.semanticError = "embedding endpoint returned invalid vector"
				return
			}
			i.vectors[items[idx].name] = vec
		}
		i.cacheHits = 0
		i.cacheMisses = len(items)
	}

	i.semanticOK = true
	i.embeddingID = embID

	if cache != nil {
		toSave := make(map[string][]float64, len(items))
		for _, it := range items {
			if vec, ok := i.vectors[it.name]; ok {
				toSave[it.hash] = vec
			}
		}
		if err := cache.Save(embID, toSave); err != nil {
			i.cacheError = err.Error()
		}
	}
}

func skillEmbeddingHash(s catalog.Skill, embedText string) string {
	if s.Fingerprint != "" {
		return strings.ToLower(s.Fingerprint)
	}
	sum := sha256.Sum256([]byte(embedText))
	return hex.EncodeToString(sum[:])
}

func validEmbeddingVector(vec []float64) bool {
	if len(vec) == 0 {
		return false
	}
	for _, v := range vec {
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return false
		}
	}
	return true
}

func buildDoc(s catalog.Skill) doc {
	nameTerms := map[string]bool{}
	headTerms := map[string]float64{}
	allTerms := map[string]float64{}

	add := func(target map[string]float64, text string, weight float64) {
		for _, term := range tokenizeDoc(text) {
			target[term] += weight
		}
	}

	nameSpaced := strings.ReplaceAll(strings.ReplaceAll(s.Name, "-", " "), "_", " ")
	nameTermList := tokenizeDoc(nameSpaced)
	for _, term := range nameTermList {
		nameTerms[term] = true
		headTerms[term] += 6.0
		allTerms[term] += 6.0
	}
	// Also keep full hyphenated name token
	fullName := strings.ToLower(strings.TrimSpace(s.Name))
	if fullName != "" {
		headTerms[fullName] += 6.0
		allTerms[fullName] += 6.0
	}

	cleanDesc := stripNegativeClauses(s.Description)
	add(headTerms, cleanDesc, 2.8)
	add(allTerms, cleanDesc, 2.8)

	if len(s.Keywords) > 0 {
		kwText := strings.Join(s.Keywords, " ")
		add(headTerms, kwText, 1.8)
		add(allTerms, kwText, 1.8)
	}

	body := truncateUTF8Bytes(s.Body, 12000)
	add(allTerms, body, 0.30)

	headLen := 0.0
	for _, w := range headTerms {
		headLen += w
	}
	length := 0.0
	for _, w := range allTerms {
		length += w
	}
	return doc{
		name:         s.Name,
		nameTermList: nameTermList,
		nameTerms:    nameTerms,
		headTerms:    headTerms,
		allTerms:     allTerms,
		headLength:   headLen,
		length:       length,
	}
}

func (i *Index) termIDF(term string) float64 {
	n := float64(len(i.docs))
	if n == 0 {
		return 0
	}
	df := float64(i.df[term])
	return math.Log(1 + (n-df+0.5)/(df+0.5))
}

type scoredDoc struct {
	name              string
	rawBM25           float64
	headBM25          float64
	normTotal         float64
	normHead          float64
	coverage          float64
	nameCoverage      float64
	matchedGroups     int
	headMatchedGroups int
	calibratedLex     float64
	semanticScore     float64
	finalScore        float64
	headContrib       map[int]float64 // concept index -> Name+Description match strength for multi-skill diversity
}

func (i *Index) Search(query string, limit int) ([]Candidate, string, string, error) {
	if limit <= 0 {
		limit = 3
	}
	if limit > 20 {
		limit = 20
	}

	concepts := analyzeQuery(query)
	nDocs := float64(len(i.docs))
	maxIDF := 1.0
	if nDocs > 0 {
		maxIDF = math.Log(1 + (nDocs+0.5)/1.5)
	}

	// Precompute reference IDF weight per concept group (for true coverage calculation).
	// Expanded enIntentAliases are capped by their origin term's IDF so rare synonyms (e.g. "auditor")
	// never inflate totalQueryIDF or hijack generic queries (e.g. "review").
	conceptWeight := make([]float64, len(concepts))
	totalQueryIDF := 0.0
	for idx, c := range concepts {
		best := 0.0
		for _, qt := range c.effectiveTerms() {
			if i.df[qt.term] > 0 {
				idf := i.effectiveTermIDF(qt)
				if idf > best {
					best = idf
				}
			}
		}
		if best == 0 {
			best = maxIDF
		}
		conceptWeight[idx] = best
		totalQueryIDF += best
	}

	semantic := map[string]float64{}
	mode := "lexical"
	degraded := i.semanticError
	if i.semanticOK && i.embedder != nil {
		vectors, err := i.embedder.Embed([]string{query})
		if err == nil && len(vectors) == 1 {
			for name, vec := range i.vectors {
				semantic[name] = math.Max(0, cosine(vectors[0], vec))
			}
			mode = "hybrid"
			degraded = ""
		} else if err != nil {
			degraded = err.Error()
		}
	}

	// Purely vague / stopword-only query in lexical mode -> clean abstention
	if len(concepts) == 0 && mode == "lexical" {
		return []Candidate{}, mode, degraded, nil
	}

	const k1, b = 1.2, 0.70
	const kHead, bHead = 1.2, 0.20

	pool := make([]scoredDoc, 0, len(i.docs))
	for _, d := range i.docs {
		rawTotal := 0.0
		rawHead := 0.0
		matchedIDF := 0.0
		matchedGroups := 0
		headMatchedGroups := 0
		nameHits := map[string]float64{}
		headContrib := map[int]float64{}

		for cIdx, c := range concepts {
			bestAll := 0.0
			bestHead := 0.0
			bestIDF := 0.0
			for _, qt := range c.effectiveTerms() {
				term := qt.term
				idf := i.effectiveTermIDF(qt)
				wMult := 1.0
				if qt.isAlias {
					wMult = 0.60
				}
				if tf := d.allTerms[term]; tf > 0 {
					sc := wMult * idf * (tf * (k1 + 1)) / (tf + k1*(1-b+b*d.length/i.avgLen))
					if sc > bestAll {
						bestAll = sc
						bestIDF = idf * wMult
					}
				}
				if htf := d.headTerms[term]; htf > 0 {
					hsc := wMult * idf * (htf * (kHead + 1)) / (htf + kHead*(1-bHead+bHead*d.headLength/i.avgHeadLen))
					if hsc > bestHead {
						bestHead = hsc
					}
				}
				if d.nameTerms[term] {
					if wMult > nameHits[term] {
						nameHits[term] = wMult
					}
				}
			}
			if bestAll > 0 {
				rawTotal += bestAll
				matchedGroups++
				if bestHead > 0 {
					matchedIDF += bestIDF
				} else {
					// Body-only concept match gets partial coverage credit so verbose bodies
					// do not outweigh exact Name/Description matches.
					matchedIDF += 0.55 * bestIDF
				}
			}
			if bestHead > 0 {
				rawHead += bestHead
				headMatchedGroups++
				headContrib[cIdx] = bestHead
			}
		}

		coverage := 0.0
		if totalQueryIDF > 0 {
			coverage = math.Min(1.0, matchedIDF/totalQueryIDF)
		}
		// IDF-weighted skill-name coverage (rare anchor tokens like "anr" or "firestore" outweigh generic prefixes)
		nameHitIDF := 0.0
		nameTotalIDF := 0.0
		for nt := range d.nameTerms {
			w := i.termIDF(nt)
			nameTotalIDF += w
			if hitWeight := nameHits[nt]; hitWeight > 0 {
				nameHitIDF += w * hitWeight
			}
		}
		nameCov := 0.0
		if nameTotalIDF > 0 && nameHitIDF > 0 {
			nameCov = nameHitIDF / nameTotalIDF
		}

		// Adjacent name-bigram check: whether consecutive concepts in the query match consecutive tokens of skill name
		nameBigramHit := hasAdjacentNameBigram(d.nameTermList, concepts)

		// Combine total BM25 with Name+Description grounding & IDF-weighted name alignment
		combinedRaw := rawTotal + 0.65*rawHead
		if nameBigramHit && nameCov >= 0.85 {
			combinedRaw *= 1.40
		} else if nameCov >= 0.85 && len(d.nameTerms) >= 2 {
			combinedRaw *= 1.0 + 0.42*coverage
		} else if nameCov > 0 {
			combinedRaw *= 1.0 + 0.22*nameCov
		}
		normTotal := combinedRaw / maxIDF
		normHead := rawHead / maxIDF

		// Absolute calibrated lexical confidence (never artificially pinned to 1.0)
		calLex := 0.0
		if normTotal > 0 {
			sat := normTotal / (normTotal + 5.5)
			calLex = sat * (0.68 + 0.32*coverage)
		}

		sem := semantic[d.name]
		final := calLex
		if mode == "hybrid" {
			final = 0.4*calLex + 0.6*sem
		}

		// Principled Abstention Gate (applies to lexical mode; hybrid relies on semantic + lexical)
		if mode == "lexical" {
			if !passesAbstentionGate(len(concepts), matchedGroups, headMatchedGroups, normTotal, normHead, coverage, len(i.docs)) {
				continue
			}
		} else if final <= 0.15 {
			continue
		}

		pool = append(pool, scoredDoc{
			name:              d.name,
			rawBM25:           combinedRaw,
			headBM25:          rawHead,
			normTotal:         normTotal,
			normHead:          normHead,
			coverage:          coverage,
			nameCoverage:      nameCov,
			matchedGroups:     matchedGroups,
			headMatchedGroups: headMatchedGroups,
			calibratedLex:     calLex,
			semanticScore:     sem,
			finalScore:        final,
			headContrib:       headContrib,
		})
	}

	if len(pool) == 0 {
		return []Candidate{}, mode, degraded, nil
	}

	sort.SliceStable(pool, func(a, b int) bool {
		if pool[a].finalScore == pool[b].finalScore {
			return pool[a].name < pool[b].name
		}
		return pool[a].finalScore > pool[b].finalScore
	})

	// Drop weak tail noise far below top candidate unless it covers distinct uncovered query concepts
	topScore := pool[0].finalScore
	selected := selectWithCompositeDiversity(pool, conceptWeight, totalQueryIDF, limit, topScore)

	results := make([]Candidate, 0, len(selected))
	for _, sd := range selected {
		skill := i.snapshot.Skills[sd.name]
		results = append(results, Candidate{
			Name:        sd.name,
			Description: skill.Description,
			Score:       round(sd.finalScore),
			Lexical:     round(sd.calibratedLex),
			Semantic:    round(sd.semanticScore),
		})
	}
	return results, mode, degraded, nil
}

// passesAbstentionGate rejects weak, body-only, or low-coverage accidental lexical hits.
func passesAbstentionGate(queryGroups, matchedGroups, headMatchedGroups int, normTotal, normHead, coverage float64, corpusSize int) bool {
	if queryGroups == 0 || matchedGroups == 0 {
		return false
	}
	// Small isolated corpora (e.g., unit tests with 2-10 skills) have compressed IDF ratios.
	if corpusSize <= 10 {
		return normTotal >= 0.45 && (headMatchedGroups >= 1 || coverage >= 0.40)
	}
	// Single-concept query must match Name/Description with genuine specificity.
	if queryGroups == 1 {
		return headMatchedGroups >= 1 && normHead >= 0.70 && normTotal >= 1.15
	}
	// Two-concept query: require at least one Name/Description hit and solid strength.
	if queryGroups == 2 {
		if headMatchedGroups == 0 {
			return false
		}
		return normTotal >= 1.20 && coverage >= 0.35
	}
	// General multi-concept query (>= 3 concepts):
	// Reject purely body-buried matches with low coverage.
	if headMatchedGroups == 0 {
		return normTotal >= 2.20 && coverage >= 0.45
	}
	// If only 1 concept matched in Name/Description out of a longer query, require strong
	// domain specificity + at least 2 total concept matches (or very high head specificity + coverage).
	if headMatchedGroups == 1 {
		if matchedGroups == 1 {
			return normHead >= 1.15 && coverage >= 0.28
		}
		return normTotal >= 1.35 && coverage >= 0.22
	}
	// 2+ concepts matched in Name/Description -> strong domain signal.
	return normTotal >= 1.15 && coverage >= 0.16
}

// selectWithCompositeDiversity preserves Rank #1 strictly by relevance, then applies
// uncovered-concept coverage reranking for ranks 2..limit so multi-skill composite tasks
// surface complementary skills rather than 5 near-duplicate skills covering the same sub-task.
func selectWithCompositeDiversity(pool []scoredDoc, conceptWeight []float64, totalQueryIDF float64, limit int, topScore float64) []scoredDoc {
	if len(pool) <= 1 || limit <= 1 || len(conceptWeight) < 4 || totalQueryIDF <= 0 {
		if len(pool) > limit {
			return pool[:limit]
		}
		return pool
	}

	// Work on top-30 pool for fast O(limit * 30) reranking
	candLimit := len(pool)
	if candLimit > 30 {
		candLimit = 30
	}
	work := make([]scoredDoc, candLimit)
	copy(work, pool[:candLimit])

	selected := make([]scoredDoc, 0, limit)
	used := make([]bool, len(work))
	covered := make([]bool, len(conceptWeight))

	// Always pick Rank #1 strictly by highest finalScore
	selected = append(selected, work[0])
	used[0] = true
	for cIdx, strength := range work[0].headContrib {
		if strength > 0 {
			covered[cIdx] = true
		}
	}

	for len(selected) < limit {
		// Compute remaining uncovered query IDF mass (based on Name+Description head coverage)
		uncoveredIDF := 0.0
		for cIdx, w := range conceptWeight {
			if !covered[cIdx] {
				uncoveredIDF += w
			}
		}
		uncoveredFrac := uncoveredIDF / totalQueryIDF

		bestIdx := -1
		bestUtility := -1.0
		for idx, cand := range work {
			if used[idx] {
				continue
			}
			// Keep candidates reasonably relevant relative to topScore
			if cand.finalScore < topScore*0.35 && cand.headMatchedGroups < 2 {
				continue
			}
			novelIDF := 0.0
			novelHeadCount := 0
			for cIdx, strength := range cand.headContrib {
				if !covered[cIdx] && strength > 0 {
					novelIDF += conceptWeight[cIdx]
					novelHeadCount++
				}
			}
			novelGain := 0.0
			if uncoveredFrac >= 0.20 && uncoveredIDF > 0 && novelHeadCount >= 2 {
				novelGain = (novelIDF / totalQueryIDF) * 0.70
			} else if uncoveredFrac >= 0.25 && uncoveredIDF > 0 && novelHeadCount == 1 && cand.finalScore >= topScore*0.45 {
				novelGain = (novelIDF / totalQueryIDF) * 0.30
			}
			utility := cand.finalScore + novelGain
			if utility > bestUtility {
				bestUtility = utility
				bestIdx = idx
			}
		}
		if bestIdx < 0 {
			break
		}
		selected = append(selected, work[bestIdx])
		used[bestIdx] = true
		for cIdx, strength := range work[bestIdx].headContrib {
			if strength > 0 {
				covered[cIdx] = true
			}
		}
	}

	return selected
}

func hasAdjacentNameBigram(nameTerms []string, concepts []queryConcept) bool {
	if len(nameTerms) < 2 || len(concepts) < 2 {
		return false
	}
	conceptHas := func(c queryConcept, target string) bool {
		for _, qt := range c.effectiveTerms() {
			if !qt.isAlias && qt.term == target {
				return true
			}
		}
		return false
	}
	for j := 0; j+1 < len(nameTerms); j++ {
		a, b := nameTerms[j], nameTerms[j+1]
		for k := 0; k < len(concepts); k++ {
			for d := 1; d <= 2 && k+d < len(concepts); d++ {
				if (conceptHas(concepts[k], a) && conceptHas(concepts[k+d], b)) ||
					(conceptHas(concepts[k], b) && conceptHas(concepts[k+d], a)) {
					return true
				}
			}
		}
	}
	return false
}

func cosine(a, b []float64) float64 {
	if len(a) == 0 || len(a) != len(b) {
		return 0
	}
	dot, na, nb := 0.0, 0.0, 0.0
	for idx := range a {
		dot += a[idx] * b[idx]
		na += a[idx] * a[idx]
		nb += b[idx] * b[idx]
	}
	if na == 0 || nb == 0 {
		return 0
	}
	return dot / (math.Sqrt(na) * math.Sqrt(nb))
}

func round(v float64) float64 { return math.Round(v*10000) / 10000 }

func (i *Index) SemanticEnabled() bool { return i.semanticOK }
func (i *Index) EmbeddingID() string   { return i.embeddingID }
func (i *Index) SemanticError() string { return i.semanticError }
func (i *Index) CacheHits() int        { return i.cacheHits }
func (i *Index) CacheMisses() int      { return i.cacheMisses }
func (i *Index) CacheError() string    { return i.cacheError }

func (c queryConcept) effectiveTerms() []queryTerm {
	if len(c.qterms) > 0 {
		return c.qterms
	}
	out := make([]queryTerm, 0, len(c.terms))
	for _, t := range c.terms {
		out = append(out, queryTerm{term: t, origin: t, isAlias: false})
	}
	return out
}

func (i *Index) effectiveTermIDF(qt queryTerm) float64 {
	idf := i.termIDF(qt.term)
	if qt.isAlias && qt.origin != "" && i.df[qt.origin] > 0 {
		origIDF := i.termIDF(qt.origin)
		if origIDF < idf {
			return origIDF
		}
	}
	return idf
}

func truncateUTF8Bytes(s string, maxBytes int) string {
	if maxBytes <= 0 || len(s) == 0 {
		return ""
	}
	if len(s) <= maxBytes {
		return s
	}
	cut := maxBytes
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut]
}
