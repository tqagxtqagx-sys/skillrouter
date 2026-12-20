//go:build !windows

package embed

import (
	"os"
)

func ensureUserOnlyDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return os.Chmod(dir, 0o700)
}

func ensureUserOnlyFile(path string) error {
	return os.Chmod(path, 0o600)
}
