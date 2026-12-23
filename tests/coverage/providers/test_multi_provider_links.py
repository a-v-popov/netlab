import argparse
import pathlib
import typing

import pytest
import yaml
from box import Box

from netsim import augment, providers
from netsim.cli import create as netlab_create
from netsim.cli import external_commands, load_snapshot, up
from netsim.providers.clab import labops as clab_labops
from netsim.providers.clab import utils as clab_utils
from netsim.providers.libvirt import labops
from netsim.utils import linuxbridge, log, templates
from netsim.utils import read as _read

# r2 (libvirt) and r3 (clab) are connected with two P2P links (3 and 6) and a user-specified bridge (7)
TOPOLOGY = pathlib.Path(__file__).parents[2] / 'topology' / 'input' / 'libvirt-clab-complex.yml'

@pytest.fixture
def topology() -> Box:
  log.init_log_system(header=False)
  topology = _read.load(str(TOPOLOGY),relative_topo_name=True,user_defaults=[])
  topology.defaults.netmiko.installed = True
  augment.main.transform(topology)
  augment.config.make_paths_absolute(topology.defaults.paths)
  providers.mark_providers(topology)
  providers.get_provider_module(topology,topology.provider).call('pre_output_transform',topology)
  return topology

def render(topology: Box, provider: str) -> str:
  p_module = providers.get_provider_module(topology,provider)
  p_topology = providers.select_topology(topology,provider)
  return templates.render_template(
            data=p_topology.to_dict() | { 'current_provider': provider },
            j2_file=p_module.get_root_template(),
            extra_path=p_module.get_template_search_path(p_topology))

# Get the Vagrantfile network definitions of a VM (without whitespace and forwarded ports)
def vagrant_networks(vagrantfile: str, node: str) -> typing.List[str]:
  n_text = vagrantfile.split(f'vm_name = "{node}"')[1].split('vm_name = ')[0]
  n_list = [ ''.join(net.split()) for net in n_text.split('.vm.network ')[1:] ]
  return [ net for net in n_list if not net.startswith('"forwarded_port"') ]

def test_clab_links(topology: Box) -> None:
  clab = yaml.safe_load(render(topology,'clab'))['topology']
  endpoints = [ l['endpoints'] for l in clab['links'] ]
  assert ['r3:eth1','host:bni0n3i1'] in endpoints           # VM-to-container P2P links
  assert ['r3:eth4','host:bni0n3i4'] in endpoints
  assert ['r3:eth5','br_ext:bni0n3i5'] in endpoints         # User-specified bridge
  assert ['r3:eth2','h2:eth1'] in endpoints                 # Container-only link
  assert { n for n,data in clab['nodes'].items() if data['kind'] == 'bridge' } == { 'input_1', 'input_5', 'br_ext' }

def test_clab_multilab_ifname(topology: Box) -> None:
  topology.defaults.multilab.id = 17
  providers.get_provider_module(topology,'libvirt').call('pre_output_transform',topology)
  assert 'host:bni17n3i1' in render(topology,'clab')
  assert ':dev=>"bni17n3i1"' in vagrant_networks(render(topology,'libvirt'),'r2')[2]

# netlab has to create all the bridges used by containers, including those shared with VMs
def test_bridge_list(topology: Box) -> None:
  c_topology = providers.select_topology(topology,'clab')
  assert clab_utils.list_bridges(c_topology,'clab') == { 'input_1', 'input_5', 'br_ext' }

def test_vagrant_links(topology: Box) -> None:
  lan, tunnel, p2p, p2p_tc, bridge = vagrant_networks(render(topology,'libvirt'),'r2')
  for net,brname in ((lan,'input_1'),(bridge,'br_ext')):
    assert net.startswith(f':public_network,:type=>"bridge",:mode=>"bridge",:dev=>"{brname}"')
  assert ':libvirt__tunnel_type=>"udp"' in tunnel
  assert p2p.startswith(':public_network,:mode=>"passthrough",:dev=>"bni0n3i1"')
  assert p2p_tc.startswith(':public_network,:mode=>"passthrough",:dev=>"bni0n3i4"')
  for net in (lan,tunnel,p2p,p2p_tc,bridge):                # Trust VM receive filters only on P2P links
    assert (':libvirt__trust_guest_rx_filters=>true' in net) == (net in (p2p,p2p_tc))

# Containers create the interfaces used by VMs, but need the libvirt management network
def test_start_order(topology: Box, monkeypatch: pytest.MonkeyPatch) -> None:
  steps: typing.List[str] = []
  def record(step: str) -> typing.Callable:
    return lambda topology,pname,sname: steps.append(f'{sname or pname} {step}')

  monkeypatch.setattr(external_commands,'run_command',lambda cmd,**kwargs: '')
  monkeypatch.setattr(up,'recreate_secondary_config',lambda topology,pname,sname: steps.append(f'{sname} config'))
  monkeypatch.setattr(up,'PROVIDER_STEPS',[ s._replace(action=record(s.phases[0])) for s in up.PROVIDER_STEPS ])
  args = argparse.Namespace(phases=up.PROVIDER_PHASES)
  up.start_providers(args,topology)
  assert steps == [
    'libvirt pre-start',
    'clab config', 'clab pre-start', 'clab start', 'clab post-start',
    'libvirt start', 'libvirt post-start' ]

  steps.clear()
  topology.libvirt.pop('providers')
  up.start_providers(args,topology)
  assert steps == [ 'libvirt pre-start', 'libvirt start', 'libvirt post-start' ]

# Simulated host: Linux bridges, libvirt networks, running VMs, and the commands executed on it
class Host:
  def __init__(self) -> None:
    self.cmds: typing.List[str] = []
    self.bridges: typing.Dict[str,str] = {}                 # Linux bridge ==> interface alias
    self.networks: typing.Dict[str,str] = {}                # Libvirt network ==> Linux bridge
    self.active: typing.Set[str] = { 'vagrant-libvirt' }
    self.vms: typing.List[str] = []
    self.fail: str = '---'                                  # Commands that should fail

  def run_command(self, cmd: typing.Union[str,list], **kwargs: typing.Any) -> typing.Union[bool,int,str]:
    cmd = cmd if isinstance(cmd,str) else ' '.join(cmd)
    self.cmds.append(cmd)
    if self.fail in cmd:
      return False
    words = cmd.split()
    if 'ip link add name' in cmd:
      self.bridges[words[5]] = ''
    elif 'alias' in words:
      self.bridges[words[5]] = words[-1]
    elif 'ip link del dev' in cmd:
      del self.bridges[words[-1]]
    elif 'virsh net-list' in cmd:
      return '\n'.join(self.networks if '--all' in words else self.active)
    elif 'virsh net-info' in cmd:
      return f'Name: {words[-1]}\nBridge:         {self.networks.get(words[-1],"virbr0")}\n'
    elif 'virsh list' in cmd:
      return '\n'.join(self.vms)
    return '' if kwargs.get('return_stdout',False) else True

  def changes(self) -> typing.List[str]:
    return [ cmd for cmd in self.cmds if ' add ' in cmd or ' del ' in cmd ]

@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Host:
  host = Host()
  monkeypatch.setattr(external_commands,'run_command',host.run_command)
  monkeypatch.setattr(linuxbridge,'bridge_exists',lambda brname: brname in host.bridges)
  monkeypatch.setattr(linuxbridge,'bridge_owner',lambda brname: host.bridges.get(brname,''))
  return host

# Transform a lab topology and prepare it for 'netlab up' or 'netlab down'
def lab_topology(tmp_path: pathlib.Path, links: str, extra: str = '') -> Box:
  t_file = tmp_path / f'topology-{len(list(tmp_path.iterdir()))}.yml'     # The file cache needs unique names
  t_file.write_text(f"""
name: test
provider: libvirt
defaults.device: eos
{extra}
nodes:
  r1:
  r2: {{ provider: clab }}
links: {links}
""")
  log.init_log_system(header=False)
  topology = _read.load(str(t_file),user_defaults=[])
  topology.defaults.netmiko.installed = True
  augment.main.transform(topology)
  augment.config.make_paths_absolute(topology.defaults.paths)
  up.prepare_providers(argparse.Namespace(),topology)
  return topology

def clab_hook(topology: Box, hook: str) -> None:
  providers.get_provider_module(topology,'clab').call(hook,providers.select_topology(topology,'clab'))

# 'netlab down' runs in another process and must not remove the bridges netlab did not create
def test_bridge_ownership(tmp_path: pathlib.Path, host: Host) -> None:
  links = '[ { r1: , r2: , bridge: br_ext }, { r1: , r2: , type: lan } ]'
  host.bridges = { 'br_ext': '' }
  clab_hook(lab_topology(tmp_path,links),'pre_start_lab')
  assert host.bridges == { 'br_ext': '', 'test_2': 'netlab:test' }

  clab_hook(lab_topology(tmp_path,links),'post_stop_lab')
  assert host.bridges == { 'br_ext': '' }
  assert not [ cmd for cmd in host.changes() if 'br_ext' in cmd ]

  host.bridges = { 'test_2': 'netlab:other' }               # Created by another lab
  clab_hook(lab_topology(tmp_path,links),'post_stop_lab')
  assert host.bridges == { 'test_2': 'netlab:other' }

@pytest.mark.parametrize('fail,remains',[
  ('ip link add',{}),                                       # For example, another interface has the same name
  ('alias',{}) ])                                           # Cannot mark the bridge: do not leave it behind
def test_bridge_failure(tmp_path: pathlib.Path, host: Host, fail: str, remains: dict) -> None:
  topology = lab_topology(tmp_path,'[ { r1: , r2: , bridge: br_ext } ]')
  host.fail = fail
  with pytest.raises((SystemExit,log.ErrorAbort)):
    clab_hook(topology,'pre_start_lab')
  assert host.bridges == remains
  log.init_log_system(header=False)

# Same checks for OVS bridges; the VMs also need the OVS virtual port
def test_ovs_bridge(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
  ovs: typing.Dict[str,str] = { 'br_ext': '' }
  def run_command(cmd: list, **kwargs: typing.Any) -> typing.Union[bool,int,str]:
    if cmd[2] == 'br-exists':
      return 0 if cmd[3] in ovs else 2
    if cmd[2] == 'br-get-external-id':
      return ovs.get(cmd[3],'') + '\n'
    if cmd[2] == 'add-br':
      ovs[cmd[3]] = cmd[-1]
    if cmd[2] == 'del-br':
      del ovs[cmd[3]]
    return ''

  monkeypatch.setattr(clab_labops,'_OVS_OK',True)
  monkeypatch.setattr(external_commands,'run_command',run_command)
  links = '[ { r1: , r2: , bridge: br_ext }, { r1: , r2: , type: lan } ]'
  topology = lab_topology(tmp_path,links,'defaults.providers.clab.bridge_type: ovs-bridge')
  clab_hook(topology,'pre_start_lab')
  assert ovs == { 'br_ext': '', 'test_2': 'netlab:test' }
  clab_hook(topology,'post_stop_lab')
  assert ovs == { 'br_ext': '' }

  assert 'kind: ovs-bridge' in render(topology,'clab')
  for net in vagrant_networks(render(topology,'libvirt'),'r1'):
    assert ':libvirt__ovs=>true' in net

  linux_bridge = vagrant_networks(render(lab_topology(tmp_path,links),'libvirt'),'r1')
  assert not [ net for net in linux_bridge if 'ovs' in net ]

# Containers have to be connected to the Linux bridge of an existing libvirt network
def test_libvirt_network(tmp_path: pathlib.Path, host: Host) -> None:
  topology = lab_topology(tmp_path,'[ { r1: , r2: , bridge: public, libvirt.permanent: true } ]')
  net = vagrant_networks(render(topology,'libvirt'),'r1')[0]
  assert net.startswith(':private_network,:libvirt__network_name=>"public"')
  assert ':libvirt__always_destroy=>false' in net

  host.networks = { 'public': 'virbr7' }
  labops.prepare_shared_network(topology.links[0])
  assert 'virsh net-start public' in host.cmds              # The network is defined, but not active
  assert '"virbr7:bni0n2i1"' in render(topology,'clab')
  clab_hook(topology,'pre_start_lab')
  clab_hook(topology,'post_stop_lab')
  assert not host.changes()

  host.networks = {}
  topology = lab_topology(tmp_path,'[ { r1: , r2: , bridge: public, libvirt.permanent: true } ]')
  with pytest.raises((SystemExit,log.ErrorAbort)):
    labops.prepare_shared_network(topology.links[0])
  log.init_log_system(header=False)

# Tell the user when a new Linux bridge has the same name as an existing libvirt network
def test_libvirt_network_warning(tmp_path: pathlib.Path, host: Host) -> None:
  topology = lab_topology(tmp_path,'[ { r1: , r2: , bridge: public } ]')
  labops.prepare_shared_network(topology.links[0])
  assert 'public' not in ' '.join(log._WARNING_LOG)
  host.networks = { 'public': 'virbr7' }
  labops.prepare_shared_network(topology.links[0])
  assert 'public' in ' '.join(log._WARNING_LOG)
  log.init_log_system(header=False)

# 'netlab up --snapshot' must not restart the containers connected to running VMs
def test_resume_lab(tmp_path: pathlib.Path, host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
  topology = lab_topology(tmp_path,'[ r1-r2 ]')
  monkeypatch.setattr(up,'recreate_secondary_config',lambda topology,pname,sname: None)
  monkeypatch.setattr(up,'status_start_provider',lambda topology,pname: None)
  monkeypatch.setattr(up,'lab_status_change',lambda topology,status: None)
  macvtap: typing.Dict[str,str] = {}
  monkeypatch.setattr(labops,'find_macvtap',lambda ifname: macvtap.get(ifname))
  args = argparse.Namespace(phases=up.PROVIDER_PHASES)
  def start_commands() -> typing.List[str]:
    return [ cmd.split()[0] for cmd in host.cmds if 'containerlab deploy' in cmd or 'vagrant up' in cmd ]

  host.vms = [ 'test_r1', 'other_r2' ]                      # The VM is running and connected to the container
  macvtap = { 'bni0n2i1': 'macvtap0' }
  up.start_providers(args,topology)
  assert start_commands() == [ 'vagrant' ]

  host.cmds.clear()                                         # After a server reboot or after VM startup failure
  host.vms = [ 'other_r2' ]
  up.start_providers(args,topology)
  assert start_commands() == [ 'containerlab', 'vagrant' ]

  host.cmds.clear()                                         # The containers were restarted, the links are lost
  host.vms = [ 'test_r1' ]
  macvtap = {}
  with pytest.raises((SystemExit,log.ErrorAbort)):
    up.start_providers(args,topology)
  assert not start_commands()
  log.init_log_system(header=False)

@pytest.mark.parametrize('nic_model,attached,allmulti,works',[
  ('virtio',True,True,True),
  ('virtio',True,False,True),                               # Libvirt copies the receive filters
  ('e1000',True,True,True),
  ('e1000',True,False,False),
  ('virtio',False,True,False) ])
def test_macvtap_status(
      tmp_path: pathlib.Path, host: Host, monkeypatch: pytest.MonkeyPatch,
      nic_model: str, attached: bool, allmulti: bool, works: bool) -> None:
  topology = lab_topology(tmp_path,'[ r1-r2 ]')
  topology.nodes.r1.libvirt.nic_model_type = nic_model
  monkeypatch.setattr(labops,'find_macvtap',lambda ifname: 'macvtap0' if attached else None)
  host.fail = '---' if allmulti else 'allmulticast'
  p_module = providers.get_provider_module(topology,'libvirt')
  if works:
    p_module.call('post_start_lab',topology)
    assert not log.pending_errors()
  else:                                                     # Stop before trying to configure the lab
    with pytest.raises((SystemExit,log.ErrorAbort)):
      p_module.call('post_start_lab',topology)
  log.init_log_system(header=False)

# Uplinks have to be set for the primary provider
def test_uplink(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(labops,'check_uplink_name',lambda link: None)
  topology = lab_topology(tmp_path,'[ { r1: , r2: , libvirt.uplink: eth7 } ]')
  assert '"macvlan:eth7"' in render(topology,'clab')
  assert ':dev=>"eth7"' in vagrant_networks(render(topology,'libvirt'),'r1')[0]
  lab_topology(tmp_path,'[ { r2: , clab.uplink: eth7 } ]')  # Container-only link
  assert not log.pending_errors()

# The interface data in the snapshot file does not contain the bridge of a link with an unmanaged peer
def test_capture_from_snapshot(tmp_path: pathlib.Path, host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / 'topology.yml').write_text("""
name: test
defaults.sources.list: [ 'package:topology-defaults.yml' ]
provider: libvirt
defaults.device: eos
nodes: { r1: , r2: { provider: clab, unmanaged: true }, r3: , r4: { provider: clab } }
links: [ r1-r2, r1-r3, r1-r4 ]
""")
  netlab_create.run(['topology.yml'],'create','Create test files')
  topology = load_snapshot(argparse.Namespace(snapshot='netlab.snapshot.pickle',instance=None),ghosts=False)
  libvirt = providers.get_provider_module(topology,'libvirt')
  def run_command(cmd: list, **kwargs: typing.Any) -> str:
    return 'vgif_r1_1 network test_1 virtio aa:bb\nvgif_r1_3 direct bni0n4i1 virtio aa:bb\n'

  monkeypatch.setattr(external_commands,'run_command',run_command)
  r1 = topology.nodes.r1
  def capture(idx: int) -> typing.Any:
    return libvirt.get_linux_intf(r1,topology,r1.interfaces[idx].ifname,'capture','',exit_on_error=False)
  assert capture(0) == 'vgif_r1_1'
  assert capture(2) == 'vgif_r1_3'
  with pytest.raises((SystemExit,log.ErrorAbort)):          # UDP tunnel between virtual machines
    capture(1)
    log.exit_on_error()
  log.init_log_system(header=False)

# MACVTAP interfaces drop multicasts unless told otherwise. Their names have to be found in sysfs
def test_macvtap_multicast(topology: Box, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
  cmds: typing.List[str] = []
  monkeypatch.setattr(labops.external_commands,'run_command',lambda cmd,**kwargs: cmds.append(' '.join(cmd)) or True)
  monkeypatch.setattr(labops.pathlib,'Path',lambda path: tmp_path / path.split('/')[-1])
  (tmp_path / 'bni0n3i1' / 'upper_macvtap0').mkdir(parents=True)
  (tmp_path / 'bni0n3i4').mkdir()                           # The second link has no MACVTAP interface

  assert labops.enable_macvtap_multicast(topology.links[2],topology)
  assert cmds == [ 'sudo ip link set dev macvtap0 allmulticast on' ]
  assert not log.pending_errors()

  assert not labops.enable_macvtap_multicast(topology.links[5],topology)
  assert len(cmds) == 1
  assert log.pending_errors()
  log.init_log_system(header=False)
