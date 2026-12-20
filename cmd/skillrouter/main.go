package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/tqagxtqagx-sys/skillrouter/internal/embed"
	"github.com/tqagxtqagx-sys/skillrouter/internal/search"
	"github.com/tqagxtqagx-sys/skillrouter/internal/server"
)

type dirsFlag []string

func (d *dirsFlag) String() string { return strings.Join(*d, string(os.PathListSeparator)) }
func (d *dirsFlag) Set(value string) error {
	*d = append(*d, value)
	return nil
}

func main() {
	log.SetOutput(os.Stderr)
	log.SetFlags(0)
	var dirs dirsFlag
	flag.Var(&dirs, "skills-dir", "directory containing Agent Skills; repeat for multiple roots")
	embeddingURL := flag.String("embedding-url", env("SKILLROUTER_EMBEDDING_URL", ""), "OpenAI-compatible embeddings endpoint; unset for local lexical retrieval")
	embeddingModel := flag.String("embedding-model", env("SKILLROUTER_EMBEDDING_MODEL", ""), "embedding model name")
	cacheDir := flag.String("cache-dir", env("SKILLROUTER_CACHE_DIR", ""), "directory for persistent incremental embedding cache; defaults to OS user cache dir")
	maxBytes := flag.Int64("max-file-bytes", 1<<20, "maximum SKILL.md/resource file size")
	autoIngest := flag.Bool("auto-ingest", false, "periodically ingest newly installed skills from native agent folders into the primary root (opt-in; default false)")
	autoIngestInterval := flag.Duration("auto-ingest-interval", server.DefaultAutoIngestInterval, "polling interval for --auto-ingest (default 30s)")
	showVersion := flag.Bool("version", false, "print version and exit")
	flag.Parse()
	if *showVersion {
		fmt.Println(server.Version)
		return
	}
	if *autoIngest && *autoIngestInterval <= 0 {
		log.Fatal("--auto-ingest-interval must be positive")
	}
	if len(dirs) == 0 {
		if raw := os.Getenv("SKILLROUTER_SKILLS_DIRS"); raw != "" {
			for _, item := range filepath.SplitList(raw) {
				if strings.TrimSpace(item) != "" {
					dirs = append(dirs, item)
				}
			}
		}
	}
	if len(dirs) == 0 {
		log.Fatal("no skills roots configured; pass --skills-dir or set SKILLROUTER_SKILLS_DIRS")
	}

	var embedder search.Embedder
	var embedCache search.VectorCache
	if *embeddingURL != "" || *embeddingModel != "" {
		if *embeddingURL == "" || *embeddingModel == "" {
			log.Fatal("--embedding-url and --embedding-model must be provided together")
		}
		embedder = &embed.OpenAICompatible{URL: *embeddingURL, Model: *embeddingModel, APIKey: os.Getenv("SKILLROUTER_EMBEDDING_API_KEY")}
		if dc, err := embed.NewDiskCache(*cacheDir); err == nil {
			embedCache = dc
		} else {
			log.Printf("warning: embedding cache unavailable (%v); using in-memory embeddings only", err)
		}
	}
	engine, err := server.NewEngineWithCache(dirs, *maxBytes, embedder, embedCache)
	if err != nil {
		log.Fatalf("initialize skillrouter: %v", err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ingestDone := startAutoIngestIfEnabled(ctx, engine, *autoIngest, *autoIngestInterval, nil, log.Default())
	if err := engine.MCPServer().Run(ctx, &mcp.StdioTransport{}); err != nil && ctx.Err() == nil {
		log.Fatalf("serve MCP: %v", err)
	}
	stop()
	if ingestDone != nil {
		<-ingestDone
	}
}

func startAutoIngestIfEnabled(ctx context.Context, engine *server.Engine, enabled bool, interval time.Duration, watchDirs []string, logger *log.Logger) <-chan struct{} {
	if !enabled {
		return nil
	}
	if logger == nil {
		logger = log.Default()
	}
	ingestor := engine.NewAutoIngestor(server.AutoIngestConfig{
		Interval:  interval,
		WatchDirs: watchDirs,
		Logger:    logger,
	})
	logger.Printf("auto-ingest enabled (interval=%s)", interval)
	done := make(chan struct{})
	go func() {
		defer close(done)
		ingestor.Run(ctx)
	}()
	return done
}

func env(name, fallback string) string {
	if value := os.Getenv(name); value != "" {
		return value
	}
	return fallback
}
