# README – Single Large Disk for FFmpeg Recording using LVM (Ubuntu)

This guide explains how to use a disk as a single large storage volume for video recording (FFmpeg), and how to expand it later without losing data.

Target disk (from your system):
- /dev/sda (3.7TB) → recording storage
- OS disk is /dev/sdb (DO NOT TOUCH)

IMPORTANT:
- All data on /dev/sda1 will be ERASED
- Backup before starting

--------------------------------------------------

GOAL
- Create one large mount point: /recordings
- Allow adding more disks later
- Keep all existing recordings safe

--------------------------------------------------

STEP 1: Unmount disk (if mounted)

Check if mounted:
mount | grep sda

If mounted:
sudo umount /dev/sda1

--------------------------------------------------

STEP 2: Create LVM Physical Volume (PV)

sudo pvcreate /dev/sda1

Verify:
sudo pvs

--------------------------------------------------

STEP 3: Create Volume Group (VG)

sudo vgcreate video_vg /dev/sda1

Verify:
sudo vgs

--------------------------------------------------

STEP 4: Create Logical Volume (LV – use full disk)

sudo lvcreate -l 100%FREE -n video_lv video_vg

Verify:
sudo lvs

--------------------------------------------------

STEP 5: Format the Logical Volume

Recommended filesystem for FFmpeg recording: EXT4

sudo mkfs.ext4 /dev/video_vg/video_lv

--------------------------------------------------

STEP 6: Mount the Volume

sudo mkdir -p /mnt/recordings

sudo mount /dev/video_vg/video_lv /mnt/recordings

Verify:
df -h /mnt/recordings

--------------------------------------------------

STEP 7: Auto-mount on Boot

Get UUID:
sudo blkid /dev/video_vg/video_lv

Edit fstab:
sudo nano /etc/fstab

Add this line (replace UUID):
UUID=xxxx-xxxx  /mnt/recordings  ext4  defaults,noatime  0  2

--------------------------------------------------

STEP 8: Change permission

sudo chown -R mediaplanet:mediaplanet /mnt/recordings
sudo chmod 755 /mnt/recordings

--------------------------------------------------

--------------------------------------------------

ADDING A NEW DISK LATER (NO DATA LOSS)

Example new disk: /dev/sdc

1. Create Physical Volume:
sudo pvcreate /dev/sdc

2. Add disk to Volume Group:
sudo vgextend video_vg /dev/sdc

3. Extend Logical Volume:
sudo lvextend -l +100%FREE /dev/video_vg/video_lv

4. Resize filesystem (online):
sudo resize2fs /dev/video_vg/video_lv

Result:
- Old recordings stay safe
- New space available immediately
- No reboot needed

--------------------------------------------------

MOVING DISKS TO ANOTHER SYSTEM

IMPORTANT:
- Move ALL LVM disks together
- Linux system must have lvm2 installed

Commands on new system:
sudo apt install lvm2
sudo vgscan
sudo vgchange -ay
sudo mount /dev/video_vg/video_lv /mnt

--------------------------------------------------

SUMMARY
- /mnt/recordingss behaves like one big disk
- Can expand anytime
- Ideal for long FFmpeg recordings
- Never remove disks from the volume group

--------------------------------------------------


