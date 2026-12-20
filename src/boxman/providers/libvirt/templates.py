"""
Building a template: a ``templates:`` entry turned into the builder that
makes its VM (:class:`~boxman.providers.libvirt.cloudinit.CloudInitTemplate`).
"""

#: The keys of a ``templates:`` entry that go to ``CloudInitTemplate`` as
#: they are written, each under the parameter named here. One that is absent
#: is not passed, which leaves that parameter's own default. ``name``,
#: ``image`` and ``workdir`` are not here: each has a rule of its own in
#: :meth:`ImagesMixin._create_templates_impl`.
TEMPLATE_KEYS = {
    'cloudinit': 'cloudinit_userdata',
    'cloudinit_metadata': 'cloudinit_metadata',
    'cloudinit_network_config': 'cloudinit_network_config',
    'cloudinit_done_marker': 'cloudinit_done_marker',
    'cloudinit_agent_timeout': 'cloudinit_agent_timeout',
    'cloudinit_guest_exec_timeout': 'cloudinit_guest_exec_timeout',
    'cloudinit_done_timeout': 'cloudinit_done_timeout',
    'cloudinit_fallback_timeout': 'cloudinit_fallback_timeout',
    'memory': 'memory',
    'vcpus': 'vcpus',
    'os_variant': 'os_variant',
    'disk_format': 'disk_format',
    'disk_size': 'disk_size',
    'network': 'network',
    'bridge': 'bridge',
}


def template_builder(session, entry, **template_kwargs):
    """
    The builder of one template, over *session*'s provider config.

    Args:
        session: The libvirt session the template is built with.
        entry: The template's ``templates:`` entry; the keys of it that
            :data:`TEMPLATE_KEYS` names are passed on.
        **template_kwargs: The builder's other parameters.
    """
    from boxman.providers.libvirt.cloudinit import CloudInitTemplate
    return CloudInitTemplate(
        provider_config=session.provider_config, **template_kwargs,
        **{parameter: entry[key]
           for key, parameter in TEMPLATE_KEYS.items()
           if key in entry})
