package fdregression

import (
	"os"
	"path/filepath"
	"runtime/debug"
	"testing"

	fs "github.com/crawlab-team/goseaweedfs"
)

func fdCount(t *testing.T) int {
	t.Helper()
	entries, err := os.ReadDir("/proc/self/fd")
	if err != nil { t.Fatal(err) }
	return len(entries)
}

// A 1024-file limit and disabled GC reproduce the production failure without
// depending on the Go finalizer to close files the scanner forgot to close.
func TestRepeatedFileScansReleaseDescriptors(t *testing.T) {
	previous := debug.SetGCPercent(-1)
	defer debug.SetGCPercent(previous)
	dir := t.TempDir()
	for i := 0; i < 96; i++ {
		name := filepath.Join(dir, string(rune('a'+i)))
		if err := os.WriteFile(name, []byte("scan fixture"), 0600); err != nil { t.Fatal(err) }
	}
	before := fdCount(t)
	for scan := 0; scan < 16; scan++ {
		files, err := fs.ListLocalFilesRecursive(dir)
		if err != nil { t.Fatalf("scan %d: %v", scan, err) }
		if len(files) != 96 { t.Fatalf("scan %d returned %d files", scan, len(files)) }
		for _, file := range files {
			if file.Name != file.Path || file.Md5 == "" { t.Fatalf("changed file metadata: %+v", file) }
		}
	}
	after := fdCount(t)
	if after > before+2 { t.Fatalf("descriptors leaked: before=%d after=%d", before, after) }
	t.Logf("16 scans / 1536 file visits; descriptors before=%d after=%d", before, after)
}

func TestMissingDirectoryReturnsErrorWithoutLeaking(t *testing.T) {
	before := fdCount(t)
	for i := 0; i < 16; i++ {
		if _, err := fs.ListLocalFilesRecursive(filepath.Join(t.TempDir(), "absent")); err == nil {
			t.Fatal("missing directory must report an error")
		}
	}
	if after := fdCount(t); after > before+2 { t.Fatalf("error path leaked: before=%d after=%d", before, after) }
}
