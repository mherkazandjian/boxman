# Two projects, two OS flavours, one ansible setup

Two boxman projects side by side, one per OS flavour, with two VMs each, and one ansible run that
reaches the VMs of both:

  - [projects/rocky9/conf.yml](projects/rocky9/conf.yml): Rocky Linux 9, cluster `rocky9`
  - [projects/centos7/conf.yml](projects/centos7/conf.yml): CentOS 7, cluster `centos7`
  - [ansible/site.yml](ansible/site.yml): the playbook `run site` runs over both

The box shows how to manage several similar infrastructures, each a project of its own, with a
single ansible setup.

## Bring them up

From this folder, in either order:

```bash
boxman --conf projects/rocky9/conf.yml up
boxman --conf projects/centos7/conf.yml up
```

Each project has its own networks (rocky9: `192.168.20.0/24` and `10.0.20.0/24`; centos7:
`192.168.21.0/24` and `10.0.21.0/24`) and its own workspace. `boxman --conf <project> destroy` tears
one down and leaves the other as it is.

## What each project writes

Everything boxman writes for a project is in that project's workspace,
`~/workspaces/boxmandev/libvirt_multi_project_cloudinit_ansible/<project>/`:

```
env.sh, ansible.cfg         # boxman's, for this project (`boxman ssh` and `run` use them)
inventory/01-hosts.yml      # this project's VMs, <project>_node01 and <project>_node02,
                            # in the group <project>
ssh_config                  # how to reach them, by the same names
id_ed25519_boxman{,.pub}    # their key pair
ssh_config.both             # Include of both projects' ssh_config (the conf's workspace.files)
```

Nothing is written in this folder, and no project writes into the other's workspace. So
`deprovision --cleanup` or `destroy` of one project removes its own files only.

## One ansible run over both projects

```bash
boxman --conf projects/rocky9/conf.yml run ping
boxman --conf projects/rocky9/conf.yml run site
```

`--conf projects/centos7/conf.yml` runs the same command. Every ansible task of either conf hands
ansible both projects' inventories and `ssh_config.both`, so each VM is reached through its own
project's ssh config:

```
ANSIBLE_SSH_ARGS="-F ssh_config.both" ansible all \
    -i ~/workspaces/boxmandev/libvirt_multi_project_cloudinit_ansible/rocky9/inventory \
    -i ~/workspaces/boxmandev/libvirt_multi_project_cloudinit_ansible/centos7/inventory \
    -m ansible.builtin.ping
```

- **Limit a run to one project** with its group: `run ping --flags "--limit rocky9"`.
- **One project not up yet:** ansible warns that its inventory is missing and goes on with the other
  project's VMs, and OpenSSH skips its missing `ssh_config`.
- **The names to use:** with `ssh_config.both`, use the `<project>_nodeNN` names. Each project also
  names its VMs `node0`, `node1`, …, and through the combined file `node0` is rocky9's (the first
  `Include`).
- **`ssh` stays on its own project:** `boxman --conf <project> ssh [vm]`, and the `ssh` task, use the
  project's own `ssh_config` and its own first VM.

## CentOS 7

CentOS 7 reached its end of life in June 2024. Its cloud image is still served (the one in
`projects/centos7/conf.yml`, from November 2022), but its Python is 2.7 (its own `python3`
package is 3.6), and ansible-core 2.17 and later need Python 3.7 or later on the managed host. So
`run ping` and `run site` fail on the centos7 VMs and go on with the rocky9 ones; the run then ends
non-zero. A centos7 VM with a Python 3 that
ansible accepts, or another flavour in its place, is up to the box's owner.

## Development

- **Edit `projects/<project>/conf.yml`, not what boxman generates from it.**
  `projects/<project>/conf.rendered.yml` is the rendered copy boxman writes on every run. It is
  git-ignored, holds this machine's absolute paths, and is not meant to be committed.
- **Ansible's own settings** (a collections path for role development, say) can be exported in the
  shell before `boxman run`: the task's environment is the shell's, plus the project's `env.sh`. For
  example:

  ```bash
  export ANSIBLE_COLLECTIONS_PATH=/path/to/my_ansible_code:~/.ansible/collections:/usr/share/ansible/collections
  boxman --conf projects/rocky9/conf.yml run site
  ```

  The directory `/path/to/my_ansible_code` holds a subdirectory `ansible_collections`, for example:

  ```
  /path/to/my_ansible_code/ansible_collections/
  ├── linux_setup
  │   ├── bootstrap
  │   │   └── roles
  │   │       ├── admin_account
  │   │       │   ├── tasks
  │   │       ├── fail2ban
  │   │       │   ├── tasks/main.yml
  │   ├── docker
  │   │   └── roles
  │   │       └── docker
  │   │           ├── tasks/main.yml
  ```
