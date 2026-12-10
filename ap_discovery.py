"""Interpret direct wired topology links without guessing physical ports."""

from dataclasses import dataclass
import re

from omada_api import OmadaApiError


def mac(value):
    value=re.sub(r'[:-]', '',str(value or '')).upper()
    if not re.fullmatch(r'[0-9A-F]{12}',value):return ''
    return '-'.join(value[n:n+2] for n in range(0,12,2))


def physical_port(value):
    if not isinstance(value,dict):return None
    if any(value.get(k) for k in ('lagId','mlagId','lagPorts','mlagPorts','standardLagPorts')):return None
    numbers=[]
    for field in ('port','standardPort'):
        raw=value.get(field)
        if raw in (None,''):continue
        if not re.fullmatch(r'(?:\d+/\d+/)?\d+',str(raw)):return None
        numbers.append(int(str(raw).split('/')[-1]))
    if not numbers or len(set(numbers))!=1 or numbers[0] not in range(1,9):return None
    return numbers[0]


@dataclass(frozen=True)
class ApLink:
    switch_mac: str
    ap_mac: str
    switch_port: int | None


def topology_ap_links(topology):
    if not isinstance(topology,dict) or not isinstance(topology.get('topologyArray'),list):
        raise OmadaApiError('Topology did not return the documented device tree.')
    links=set()

    def kind(node):
        value=node.get('type')
        return node.get('omadaDeviceType') if value=='other' else value

    def walk(nodes,parent=None,depth=0):
        if depth>100:raise OmadaApiError('Topology tree exceeded the supported depth.')
        for node in nodes:
            if not isinstance(node,dict):raise OmadaApiError('Topology contained an invalid device node.')
            if parent and {kind(parent),kind(node)}=={'ap','switch'}:
                switch,ap=(parent,node) if kind(parent)=='switch' else (node,parent)
                wired=node.get('wiredUpInfo')
                if (isinstance(wired,dict) and not node.get('wirelessUpInfo')
                        and not node.get('wirelessUplink') and not node.get('wiredUpInfos')
                        and not any(n.get('disconnected') or n.get('stackGroup') or n.get('macList') for n in (parent,node))):
                    switch_mac,ap_mac=mac(switch.get('mac')),mac(ap.get('mac'))
                    endpoint=wired.get('upLinkPort' if switch is parent else 'port')
                    port=physical_port(endpoint)
                    if endpoint and port is None:continue
                    if switch_mac and ap_mac and not wired.get('blocked'):
                        links.add(ApLink(switch_mac,ap_mac,port))
            children=node.get('successors') or []
            if not isinstance(children,list):raise OmadaApiError('Topology contained invalid successors.')
            walk(children,node,depth+1)

    walk(topology['topologyArray'])
    return links


def select_ap_evidence(switch_mac, port_records, links, *, ap_port=8):
    """Return candidate records, whether the selected port is proven, and a conflict."""
    related=[link for link in links if link.switch_mac==switch_mac]
    records={mac:dict(record) for mac,record in port_records.items()}
    for link in related:
        if link.switch_port==ap_port:
            if link.ap_mac in records:
                records[link.ap_mac]['_source']=str(records[link.ap_mac].get('_source') or 'switch port table')+f' + topology port {ap_port}'
            else:records[link.ap_mac]={'mac':link.ap_mac,'_source':f'topology port {ap_port}'}
    if records:
        for candidate in records:
            if any(link.ap_mac==candidate and (link.switch_mac!=switch_mac or link.switch_port not in (None,ap_port)) for link in links):
                return {},True,f'Port-{ap_port} and topology evidence disagree about the AP connection. Resolve the connection before continuing.'
        return records,True,''
    # A unique direct MAC association can match an AP without inventing a port.
    for link in related:
        if link.switch_port is None:
            if any(other.ap_mac==link.ap_mac and (other.switch_mac!=switch_mac or other.switch_port not in (None,ap_port)) for other in links):
                return {},False,'Topology reports conflicting switch/port associations for this AP. Resolve the connection before continuing.'
            records[link.ap_mac]={'mac':link.ap_mac,'_source':'topology MAC association'}
    return records,False,''
