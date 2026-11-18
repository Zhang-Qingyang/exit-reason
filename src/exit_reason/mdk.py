"""Read target macros, include directories and source membership from MDK XML."""
from pathlib import Path
import xml.etree.ElementTree as ET


def units_from_mdk(root, config):
    project = root / config['project']
    tree = ET.parse(project)
    targets = tree.findall('.//Target')
    target = next((t for t in targets if t.findtext('TargetName') == config['target']), None)
    if target is None:
        raise ValueError('Configured MDK target does not exist')
    options = target.find('TargetOption')
    cpu = options.findtext('TargetCommonOption/Cpu', '')
    device = options.findtext('TargetCommonOption/Device', '')
    if 'Cortex-M7' not in cpu or device != config['device']:
        raise ValueError('MDK CPU/device changed; review the analysis target')
    controls = options.find('TargetArmAds/Cads/VariousControls')
    if controls is None:
        raise ValueError('MDK C compiler options are missing')
    arguments = ['-target', 'arm-none-eabi', '-mcpu=cortex-m7', '-mthumb',
                 '-mfpu=fpv5-d16', '-mfloat-abi=hard', '-std=c99', '-fshort-enums', '-fshort-wchar']
    for define in controls.findtext('Define', '').split(','):
        if define.strip():
            arguments.append('-D' + define.strip())
    arguments += ['-isystem', config.get('libc_include', '/usr/lib/arm-none-eabi/include')]
    for include in controls.findtext('IncludePath', '').split(';'):
        if include.strip():
            arguments.append('-I' + str((project.parent / include.replace('\\', '/')).resolve()))
    units = []
    for file in target.findall('.//Groups/Group/Files/File'):
        path = (project.parent / file.findtext('FilePath').replace('\\', '/')).resolve()
        if path.suffix == '.c' and any(path.match(p) for p in config['include']):
            units.append(dict(file=str(path), arguments=arguments))
    return units
