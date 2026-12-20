//go:build windows

package embed

import (
	"fmt"
	"os"

	"golang.org/x/sys/windows"
)

func ensureUserOnlyDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return setCurrentUserOnlyACL(dir, true)
}

func ensureUserOnlyFile(path string) error {
	return setCurrentUserOnlyACL(path, false)
}

// setCurrentUserOnlyACL applies a protected DACL granting full access solely to
// the current process user SID and stripping all inherited permissions.
func setCurrentUserOnlyACL(path string, isDir bool) error {
	tokenUser, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return fmt.Errorf("get current Windows user SID: %w", err)
	}
	if tokenUser == nil || tokenUser.User.Sid == nil {
		return fmt.Errorf("current Windows user SID is empty")
	}

	var inheritance uint32 = windows.NO_INHERITANCE
	if isDir {
		inheritance = windows.SUB_CONTAINERS_AND_OBJECTS_INHERIT
	}

	// FILE_ALL_ACCESS (STANDARD_RIGHTS_REQUIRED | SYNCHRONIZE | 0x1FF) avoids
	// NTFS splitting GENERIC_ALL + inherit flags into separate directory/inherit ACEs.
	const fileAllAccess windows.ACCESS_MASK = windows.STANDARD_RIGHTS_REQUIRED | windows.SYNCHRONIZE | 0x1FF

	entries := []windows.EXPLICIT_ACCESS{
		{
			AccessPermissions: fileAllAccess,
			AccessMode:        windows.GRANT_ACCESS,
			Inheritance:       inheritance,
			Trustee: windows.TRUSTEE{
				TrusteeForm:  windows.TRUSTEE_IS_SID,
				TrusteeType:  windows.TRUSTEE_IS_USER,
				TrusteeValue: windows.TrusteeValueFromSID(tokenUser.User.Sid),
			},
		},
	}

	acl, err := windows.ACLFromEntries(entries, nil)
	if err != nil {
		return fmt.Errorf("build current-user Windows ACL: %w", err)
	}

	err = windows.SetNamedSecurityInfo(
		path,
		windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION,
		nil,
		nil,
		acl,
		nil,
	)
	if err != nil {
		return fmt.Errorf("apply current-user Windows ACL to %q: %w", path, err)
	}
	return nil
}
